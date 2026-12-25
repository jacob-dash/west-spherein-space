"""WestViewer: a movie and TV show aggregator for a phone or TV browser (west.spherein.space).

What is out there comes from Cinemeta (Stremio's public metadata service, IMDb ids,
no key): popular / top rated / new catalogs by genre, search, full details and
every episode of a series with its air date. TVmaze's public schedule adds what
aired on US television and streaming today.

Playback is embedded from the public embed players (VidLink, VidFast, VidSrc, ...),
looked up by IMDb or TMDB id. Which players there are, and the URL shape of each,
is a list here (DEFAULT_PROVIDERS) that providers.json in the data folder can
replace without touching the code. The page switches between them, and the
players that report the playback position (postMessage) keep your place.

Your list, what you have watched and where you stopped are kept in PostgreSQL (database
west, tables list_items and watch; sphere_pg.py), so the phone and the TV share them. The
rules for places, watched marks and watching again are in watch_state.py and docs/progress.md.

It listens on loopback (0.0.0.0 in the cluster, --bind). The Cloudflare Tunnel sends
west.spherein.space through the sphere-auth gateway, whose X-Sphere-Auth header says who
is signed in. Requests made on this PC itself, not through the tunnel, need no sign-in to
read; changes made that way also need the X-West-Token header.

Python 3.10+ with requirements.txt (cryptography, psycopg):  python server.py [--port 8870]
"""
import argparse
import gzip
import hashlib
import base64
import http.client
import ipaddress
import json
import os
import re
import secrets
import socket
import ssl
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import Future, ThreadPoolExecutor, wait as futures_wait
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, urlencode, urlsplit

ROOT = Path(__file__).resolve().parent
STATE = Path(os.environ.get("WESTVIEWER_DATA") or Path(os.environ.get("LOCALAPPDATA") or ROOT) / "WestViewer")
STATE.mkdir(parents=True, exist_ok=True)


def _console(stream):
    """A real console window (on Windows, NUL also says it is a terminal, so ask the console itself)."""
    try:
        if stream is None or not stream.isatty():
            return False
        if os.name != "nt":
            return True
        import ctypes
        import msvcrt
        mode = ctypes.c_uint32()
        return bool(ctypes.windll.kernel32.GetConsoleMode(msvcrt.get_osfhandle(stream.fileno()), ctypes.byref(mode)))
    except (AttributeError, ValueError, OSError):
        return False


class _RotatingLog:
    """server.log, moved aside to server.log.1 whenever it passes 2 MB (at start and while running)."""
    LIMIT = 2_000_000

    def __init__(self, path):
        self.path, self.lock = path, threading.RLock()
        try:
            if path.stat().st_size > self.LIMIT:
                path.replace(path.with_suffix(".log.1"))
        except OSError:
            pass
        self.f = open(path, "a", buffering=1, encoding="utf-8")

    def write(self, text):
        with self.lock:
            n = self.f.write(text)
            if "\n" in text:
                try:
                    if os.fstat(self.f.fileno()).st_size > self.LIMIT:
                        self.f.close()   # Windows cannot rename a file that is open
                        try:
                            self.path.replace(self.path.with_suffix(".log.1"))
                        except OSError:
                            pass
                        self.f = open(self.path, "a", buffering=1, encoding="utf-8")
                except (OSError, ValueError):
                    pass
            return n

    def flush(self):
        with self.lock:
            self.f.flush()

    def isatty(self):
        return False

    def fileno(self):
        return self.f.fileno()

    def __getattr__(self, name):
        return getattr(self.f, name)


# No console (pythonw, or started detached with output thrown away): keep a log, moved aside past 2 MB.
# In a container (SPHERE_LOG_STDOUT=1) the output stays on stdout for the cluster's log.
if not (_console(sys.stdout) and _console(sys.stderr)) and not os.environ.get("SPHERE_LOG_STDOUT"):
    sys.stdout = sys.stderr = _RotatingLog(STATE / "server.log")

sys.path.insert(0, str(ROOT))
from sphere_auth import identity as sphere_identity  # noqa: E402
from sphere_errors import Errors  # noqa: E402
from sphere_kit import build_info, health, write_json  # noqa: E402
import discover  # noqa: E402
import sphere_pg  # noqa: E402
import watch_state  # noqa: E402

WEB = ROOT / "web"
OPEN = {   # served without a session
    "/manifest.json": (WEB / "manifest.json", "application/manifest+json"),
    "/icon.svg": (WEB / "icon.svg", "image/svg+xml"),
    "/tv.js": (WEB / "tv.js", "text/javascript"),
    "/sphere-ui.css": (WEB / "sphere-ui.css", "text/css"),   # shared theme tokens (auth-spherein-space/clients)
    "/sphere-media.css": (WEB / "sphere-media.css", "text/css"),   # browse UI shared with anime, manga and west
    "/party.js": (WEB / "party.js", "text/javascript"),   # the owner's side of a watch party (same file in anime, whose server holds it)
    "/tv.apk": (ROOT / "firetv" / "WestTV.apk", "application/vnd.android.package-archive"),   # the Fire TV app (no secrets in it)
}
REVALIDATE = {"/tv.js", "/sphere-ui.css", "/sphere-media.css", "/party.js"}   # change with the page: always asked again (ETag), never stale
HEADERS = {
    "X-Robots-Tag": "noindex, nofollow",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "X-Frame-Options": "DENY",
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; img-src 'self'; frame-ancestors 'none'; "
                               "base-uri 'none'; form-action 'none'",
}
# The app page: its inline script is allowed by hash (worked out from index.html as it is on disk).
# Players and trailers are other sites in an iframe, hence frame-src https:.
APP_CSP = ("default-src 'self'; script-src 'self' {hashes} 'report-sample'; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; "
           "connect-src 'self' {watch}; frame-src https:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'; "
           "report-uri /csp-report")


# Where a watch party lives (anime's server answers there): the page says what it plays. web/party.js works the address out itself.
WATCH_PARTY = "https://" + os.environ.get("WESTVIEWER_WATCH_HOST", "watch.spherein.space")


def log(*parts):
    print(time.strftime("%Y-%m-%d %H:%M:%S"), *parts, flush=True)


class Problem(Exception):
    def __init__(self, status, text):
        super().__init__(text)
        self.status, self.text = status, text


class Upstream(Exception):
    """A source that could not be reached or answered nonsense."""


CONTROL = re.compile(r"[\x00-\x1f\x7f]")
IMDB = re.compile(r"tt\d{1,10}")


# ----------------------------------------------------------- fetching ----

API_UA = "WestViewer/1.0 (personal catalog)"
BROWSER_UA = "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0 Safari/537.36"


META_MAX = 8_000_000    # the largest answer read from a metadata source (a long series' episode list is ~1 MB)
PROBE_MAX = 4096        # what a player health check reads


class _SameHostRedirect(urllib.request.HTTPRedirectHandler):
    """Follows a redirect only to https on the same host; anything else comes back as the 3xx itself."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        a, b = urlsplit(req.full_url), urlsplit(newurl)
        if b.scheme != "https" or (b.hostname or "").lower() != (a.hostname or "").lower():
            return None
        return super().redirect_request(req, fp, code, msg, headers, newurl)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *_args, **_kw):
        return None   # urllib then raises HTTPError for the 3xx


class _SharedTLS(urllib.request.HTTPSHandler):
    """One TLS context for every request to a source, made at the first one. urllib otherwise builds a new
    one per request, which reads Windows' certificate store again each time (about 25 ms of CPU)."""

    shared = None

    def https_open(self, req):
        if _SharedTLS.shared is None:
            context = ssl.create_default_context()
            context.set_alpn_protocols(["http/1.1"])
            _SharedTLS.shared = context
        return self.do_open(http.client.HTTPSConnection, req, context=_SharedTLS.shared)


same_host_opener = urllib.request.build_opener(_SameHostRedirect, _SharedTLS)
no_redirect_opener = urllib.request.build_opener(_NoRedirect, _SharedTLS)


def fetch(url, timeout=20, headers=None, limit=META_MAX, follow=True, truncate=False):
    """(status, body bytes), at most `limit` bytes (more raises Upstream, or is cut off with truncate=True).
    Redirects are followed only to https on the same host (follow=False: never). Network failures raise Upstream."""
    req = urllib.request.Request(url, headers={"User-Agent": API_UA, "Accept": "application/json", **(headers or {})})

    def read(r):
        body = r.read(limit + 1)
        if len(body) > limit:
            if not truncate:
                raise Upstream(f"{urlsplit(url).netloc}: answer too large")
            body = body[:limit]
        return body
    try:
        with (same_host_opener if follow else no_redirect_opener).open(req, timeout=timeout) as r:
            return r.status, read(r)
    except urllib.error.HTTPError as e:
        try:
            return e.code, read(e)
        finally:
            e.close()
    except (urllib.error.URLError, OSError, ValueError, http.client.HTTPException) as e:
        raise Upstream(f"{urlsplit(url).netloc}: {type(e).__name__}") from None


def fetch_json(url, **kw):
    status, body = fetch(url, **kw)
    if status >= 400:
        raise Upstream(f"{urlsplit(url).netloc} answered {status}")
    try:
        return json.loads(body)
    except ValueError:
        raise Upstream(f"{urlsplit(url).netloc} sent no JSON") from None


class _Flight:
    """One answer being made: whoever asked for the same key meanwhile gets this answer, or this error."""
    __slots__ = ("done", "value", "error")

    def __init__(self):
        self.done, self.value, self.error = threading.Event(), None, None


class TTLCache:
    """key -> value for a while. Requests for the same missing key at the same time wait for one answer, and when
    making it fails they all get that failure at once instead of each trying the slow source again in turn (the same
    as anime's). A value that cannot be fetched again is served stale for up to a day rather than failing."""

    KEEP = 86400

    def __init__(self, size=2000):
        self.size, self.data, self.lock, self.pending, self.swept = size, {}, threading.Lock(), {}, 0.0

    def get(self, key, seconds, make, force=False):
        if not force and (hit := self.fresh(key, seconds)):
            return hit[1]
        with self.lock:
            flight = self.pending.get(key)
            mine = flight is None
            if mine:
                flight = self.pending[key] = _Flight()
        if not mine:
            flight.done.wait()
            if flight.error is not None:
                raise flight.error
            return flight.value
        try:
            flight.value = self._make(key, make)
            return flight.value
        except BaseException as e:
            flight.error = e
            raise
        finally:
            with self.lock:
                self.pending.pop(key, None)
            flight.done.set()

    def _make(self, key, make):
        try:
            value = make()
        except Problem:
            raise
        except Exception as e:   # noqa: BLE001 - unreachable, or an answer of a shape the code did not expect
            if not isinstance(e, Upstream):
                log(f"[cache] {key[0]}: {type(e).__name__}: {str(e)[:160]}")
            if (old := self.fresh(key, self.KEEP)) is not None:
                return old[1]
            if isinstance(e, Upstream):
                raise
            raise Upstream(f"{key[0]}: unexpected answer") from None
        self.put(key, value)
        return value

    def fresh(self, key, seconds):
        hit = self.data.get(key)
        return hit if hit and time.time() - hit[0] < seconds else None

    def peek(self, key):
        """Whatever is kept for `key` (up to a day old), without fetching: None when nothing is."""
        hit = self.fresh(key, self.KEEP)
        return hit[1] if hit else None

    def put(self, key, value):
        with self.lock:
            now = time.time()
            if now - self.swept > 60:   # nothing is served past a day (the stale fallback), so older entries go
                self.swept = now
                for k in [k for k, v in self.data.items() if now - v[0] > self.KEEP]:
                    del self.data[k]
            if len(self.data) >= self.size:   # the older half goes
                for k in sorted(self.data, key=lambda k: self.data[k][0])[: self.size // 2]:
                    del self.data[k]
            self.data[key] = (time.time(), value)


class BoundedPool:
    """A thread pool whose backlog is capped. Past `cap` jobs waiting or running, submit() fails fast (the
    future carries Upstream "busy", which every caller already treats as a source that did not answer), and a
    job that waited longer than `max_wait` seconds for a worker is dropped unrun (Upstream "expired"): whoever
    asked has stopped waiting by then, so a burst cannot pile up lookups nobody will read."""

    def __init__(self, workers, cap, max_wait, name):
        self.cap, self.max_wait, self.name = cap, max_wait, name
        self.executor = ThreadPoolExecutor(max_workers=workers, thread_name_prefix=name)
        self.lock, self.pending, self.refused, self.expired, self.said = threading.Lock(), 0, 0, 0, 0.0

    def submit(self, fn, *args, **kw):
        with self.lock:
            if self.pending >= self.cap:
                self.refused += 1
                self._note("busy")
                f = Future()
                f.set_exception(Upstream(f"{self.name}: busy"))
                return f
            self.pending += 1
        queued = time.monotonic()

        def run():
            if time.monotonic() - queued > self.max_wait:
                with self.lock:
                    self.expired += 1
                    self._note("expired")
                raise Upstream(f"{self.name}: expired in queue")
            return fn(*args, **kw)

        try:
            f = self.executor.submit(run)
        except BaseException:
            with self.lock:
                self.pending -= 1
            raise
        f.add_done_callback(self._done)
        return f

    def _done(self, _f):
        with self.lock:
            self.pending -= 1

    def _note(self, what):   # under self.lock; one log line per 30 s at most
        now = time.monotonic()
        if now - self.said > 30:
            self.said = now
            log(f"[pool] {self.name} {what}: {self.pending} pending (cap {self.cap}); refused {self.refused}, expired {self.expired} so far")


cache = TTLCache()
# Two pools, so a calendar or Continue watching that looks up dozens of titles never queues search, the TV
# schedule or the sports scores behind it. Both are capped: meta takes a search (2 jobs), the TV schedule (4)
# and the live scores (one per game on now) from many requests at once; bulk takes two full calendars (80 titles
# each) before it refuses, and a refused or expired title falls back to the cached copy in gather().
# max_wait: meta's callers wait at most ~20 s (a fetch's own timeout); bulk keeps late lookups a minute, since
# they fill the cache for the next Continue watching / Calendar.
pool = BoundedPool(workers=8, cap=64, max_wait=20, name="meta")
bulk = BoundedPool(workers=4, cap=160, max_wait=60, name="bulk")


def gather(jobs, seconds, fallback=lambda _key: None):
    """{key: result} of the jobs (key -> future) that finished within `seconds`. A late or failed one takes
    fallback(key) instead (None: left out); late ones keep running and fill the cache for the next request."""
    done, _ = futures_wait(list(jobs.values()), timeout=seconds)
    out = {}
    for key, job in jobs.items():
        value = None
        if job in done:
            try:
                value = job.result()
            except (Upstream, Problem):
                value = fallback(key)
            except Exception as e:   # noqa: BLE001 - one title must not fail the whole list
                log(f"[gather] {key}: {type(e).__name__}: {str(e)[:160]}")
                value = fallback(key)
        else:
            value = fallback(key)
        if value is not None:
            out[key] = value
    return out


def rows(value):
    """The dicts in a list a source sent (anything else in it, or no list at all, is skipped)."""
    return [x for x in value if isinstance(x, dict)] if isinstance(value, list) else []


class WatchedFile:
    """A file's parsed contents, read again only when it changes (looked at no more than once a second)."""

    def __init__(self, path, parse, default=None):
        self.path, self.parse, self.default = Path(path), parse, default
        self.stamp, self.checked, self.value, self.lock = None, -1.0, default, threading.Lock()

    def get(self):
        if time.monotonic() - self.checked < 1:
            return self.value
        with self.lock:
            self.checked = time.monotonic()
            try:
                st = self.path.stat()
            except OSError:
                self.stamp, self.value = None, self.default
                return self.value
            if (st.st_mtime_ns, st.st_size) != self.stamp:
                try:
                    self.value = self.parse(self.path.read_bytes())
                except (OSError, ValueError, TypeError) as e:
                    log(f"[files] cannot read {self.path.name}: {type(e).__name__}")
                    self.value = self.default
                self.stamp = (st.st_mtime_ns, st.st_size)
            return self.value


save_json = write_json   # unique temp file, fsync, rename (retried while Windows holds the target)


# ------------------------------------------------------------- sign-in ----
# The sphere-auth gateway in front of this site signs people in; its X-Sphere-Auth
# v2 assertion is checked here too, and only the owner's GitHub ids (the gateway's allowedGithubIds) pass.

def _sibling(name, marker, *fallbacks):
    """A neighbouring project: next to this one, else under Desktop/Infrastructure, else the old places."""
    for found in (ROOT.parent / name, Path.home() / "Desktop" / "Infrastructure" / name, *fallbacks):
        if (found / marker).is_file():
            return found
    return ROOT.parent / name


NEWSMAP_ENV = Path(os.environ.get("NEWSMAP_DIR") or _sibling("NewsMap", ".env")) / ".env"
SPHERE_CONFIG = Path(os.environ.get("SPHERE_AUTH_DIR") or _sibling(
    "auth-spherein-space", "sphere.config.json", Path.home() / ".t3" / "projects" / "auth-spherein-space")) / "sphere.config.json"


def parse_env(raw):
    found = {}
    for line in raw.decode("utf-8", "replace").splitlines():
        name, sep, value = line.strip().partition("=")
        if sep and not name.startswith("#"):
            found[name.strip()] = value.strip().strip('"').strip("'")
    return found


newsmap_env = WatchedFile(NEWSMAP_ENV, parse_env, {})
sphere_config = WatchedFile(SPHERE_CONFIG, lambda raw: json.loads(raw.decode("utf-8-sig")), {})


def allowed_ids():
    """The gateway's allowedGithubIds; NewsMap's ADMIN_GITHUB_IDS only when the gateway's config can't be read."""
    ids = (sphere_config.get() or {}).get("allowedGithubIds")
    if not isinstance(ids, list):
        ids = newsmap_env.get().get("ADMIN_GITHUB_IDS", "").replace(" ", "").split(",")
    return {str(i) for i in ids if str(i).isascii() and str(i).isdigit()}


def sphere_user(token, hostname):
    """Who the gateway vouches for on `hostname` (this site's own public name). Guest links and People are signed
    with the owner's id and carry "guest" in amr: they may browse and watch, never see or change the owner's list,
    progress, history or calendar (see GUEST_EMPTY and the POST branch in handle_route)."""
    if not token:
        return None
    p = sphere_identity(token, None, guests=True, expect_host=hostname)
    if not p or str(p.get("sub")) not in allowed_ids():
        return None
    amr = p.get("amr") if isinstance(p.get("amr"), list) else []
    return {"id": str(p["sub"]), "login": str(p.get("login") or ""), "guest": "guest" in amr}


# What a guest gets instead of the owner's own data.
GUEST_EMPTY = {"/api/continue": {"items": []}, "/api/calendar": {"items": []}, "/api/library": {"list": [], "history": []}}
GUEST_STATE = {"listed": False, "seen": [], "up": None, "places": {}, "ages": {}, "s": None, "e": None, "t": 0, "d": 0}


# ------------------------------------------------------------ Cinemeta ----

CINEMETA = "https://v3-cinemeta.strem.io"
CATALOGS = "https://cinemeta-catalogs.strem.io"
TYPES = ("movie", "series")
LISTS = {"popular": "top", "top": "imdbRating", "new": "year"}
GENRES = ["Action", "Adventure", "Animation", "Biography", "Comedy", "Crime", "Documentary", "Drama", "Family", "Fantasy",
          "History", "Horror", "Mystery", "Romance", "Sci-Fi", "Sport", "Thriller", "War", "Western"]
SERIES_GENRES = GENRES + ["Reality-TV", "Talk-Show", "Game-Show"]


def poster_of(m, size="medium"):
    p = m.get("poster") or ""
    if "images.metahub.space/poster/" in p:
        return re.sub(r"/poster/\w+/", f"/poster/{size}/", p)
    return p if p.startswith("https://") else (f"https://images.metahub.space/poster/{size}/{m['id']}/img" if m.get("id") else "")


def year_of(m):
    y = str(m.get("releaseInfo") or m.get("year") or "")
    return y[:10]


def card(m, kind):
    """The few fields a poster card needs."""
    mid = str(m.get("imdb_id") or m.get("id") or "")
    if not IMDB.fullmatch(mid):
        return None
    m = {**m, "id": mid}
    out = {"id": mid, "type": kind, "name": str(m.get("name") or "")[:200], "year": year_of(m), "poster": poster_of(m)}
    if m.get("imdbRating"):
        out["rating"] = str(m["imdbRating"])[:4]
    if https_url(m.get("background")):
        out["bg"] = https_url(m["background"])
    if https_url(m.get("logo")):
        out["logo"] = https_url(m["logo"])
    if m.get("description"):
        out["text"] = str(m["description"])[:400]
    if genres := texts(m.get("genres") or m.get("genre"), 4, 40):
        out["genres"] = genres
    return out if out["name"] else None


def texts(value, count, length):
    """A short list of short strings from whatever a source sent (a list, or one string)."""
    if isinstance(value, str):
        value = [value]
    if not isinstance(value, list):
        return []
    return [str(v)[:length] for v in value if isinstance(v, (str, int, float)) and str(v).strip()][:count]


def rating_number(value):
    """An IMDb rating as a number ("N/A", empty and nonsense count as 0)."""
    try:
        n = float(value)
    except (TypeError, ValueError):
        return 0.0
    return n if 0 <= n <= 10 else 0.0


def cards(metas, kind):
    seen, out = set(), []
    for m in rows(metas):
        c = card(m, kind)
        if c and c["id"] not in seen:
            seen.add(c["id"])
            out.append(c)
    return out


def catalog(kind, which, genre="", skip=0):
    cid = LISTS[which]
    extra = []
    if which == "new":
        extra.append(f"genre={genre or datetime.now().year}")
    elif genre:
        extra.append(f"genre={quote(genre)}")
    if skip:
        extra.append(f"skip={skip}")
    url = f"{CATALOGS}/{cid}/catalog/{kind}/{cid}" + ("/" + "&".join(extra) if extra else "") + ".json"
    key = ("catalog", kind, which, genre, skip)
    def run():
        items = cards(fetch_json(url).get("metas"), kind)
        if which == "top":   # Cinemeta's "imdbRating" catalog is only loosely ordered; each page is sorted here
            items.sort(key=lambda c: -rating_number(c.get("rating")))
        return items
    return cache.get(key, 6 * 3600, run)


def search(q):
    """Films and series by title. Nothing found is an answer; a failed lookup is an
    outage when the other one found nothing either. Each half is
    kept on its own, so one that failed is asked again next time instead of staying empty for an hour."""
    def find(kind):
        # safe="": a "/" or ".." in the search text must stay part of the text, not become part of the path.
        url = f"{CINEMETA}/catalog/{kind}/top/search={quote(q, safe='')}.json"
        return cache.get(("search", kind, q.lower()), 3600, lambda: cards(fetch_json(url).get("metas"), kind))
    out, failed = {}, None
    for kind, job in {k: pool.submit(find, k) for k in TYPES}.items():
        try:
            out[kind] = job.result()
        except Upstream as e:
            log(f"[search] {kind}: {e}")
            out[kind], failed = [], e
    if failed and not any(out.values()):
        raise failed
    return {"movies": out["movie"], "series": out["series"]}


# ----------------------------------------------------- by what it is about ----
# A read-only file in the image (discover.py): finding a title by its story, and titles like this one. Without the
# file the site works as before: search by title, and the genre's popular list as "More like this".

def _catalogue():
    try:
        return discover.Catalogue()
    except Exception as e:   # noqa: BLE001 - a damaged file can fail in any way, and the site runs without it
        log(f"[discover] off: {type(e).__name__}: {e}")
        return None


CATALOGUE = _catalogue()
SCANS = 4   # a search reads every vector (0.2 s of CPU): one at a time, three may wait, the next hear it is busy
scan_room, scan_lock = threading.BoundedSemaphore(SCANS), threading.Lock()


def scan(*args):
    if not scan_room.acquire(blocking=False):
        raise Problem(503, "Busy. Try again in a moment.")
    try:
        with scan_lock:
            return CATALOGUE.find(*args)
    finally:
        scan_room.release()


def about(q):
    """Titles that fit what was typed by their story. Nothing for a single word: that is a name, and Cinemeta's job."""
    if CATALOGUE is None or sum(not w.isdigit() for w in set(discover.words(q))) < 2:
        return []
    return cache.get(("about", q.lower()), 6 * 3600, lambda: scan(q, 24))


def like(kind, mid):
    """{"items": titles like this one, "open": whether they come from the file}: its neighbours there, else (newer than
    the file) by its description, else its genre's popular ones."""
    def from_file():
        if (found := CATALOGUE.like(mid)) is not None:
            return found
        m = meta(kind, mid)
        if len(m.get("text") or "") <= 60:
            return []
        return [c for c in scan(f"{', '.join(m.get('genres') or [])}. {m['text'][:1500]}", 25, False) if c["id"] != mid][:24]

    def run():
        if CATALOGUE is not None:
            try:
                if found := from_file():
                    return {"items": found, "open": True}
            except (Problem, Upstream):
                raise
            except Exception as e:   # noqa: BLE001 - damage inside the file, or no word model
                log(f"[discover] like {mid}: {type(e).__name__}: {str(e)[:160]}")
        genre = next((g for g in meta(kind, mid).get("genres") or [] if g in SERIES_GENRES), "")
        return {"items": [c for c in catalog(kind, "popular", genre) if c["id"] != mid][:24], "open": False}
    return cache.get(("like", kind, mid), 24 * 3600, run)


def iso_ts(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def meta(kind, mid, force=False):
    """Everything about one title, episodes grouped by season."""
    def run():
        m = fetch_json(f"{CINEMETA}/meta/{kind}/{mid}.json", timeout=15).get("meta")
        if not isinstance(m, dict) or not m.get("name"):
            raise Problem(404, "Not found")
        out = card({**m, "id": mid}, kind) or {"id": mid, "type": kind, "name": mid}
        out.update({
            "text": str(m.get("description") or "")[:4000],
            "released": str(m.get("released"))[:40] if m.get("released") else None,
            "runtime": str(m.get("runtime") or "")[:40],
            "cast": texts(m.get("cast"), 12, 80),
            "director": texts(m.get("director"), 4, 80),
            "writer": texts(m.get("writer"), 4, 80),
            "country": str(m.get("country") or "")[:120],
            "awards": str(m.get("awards") or "")[:300],
            "status": str(m.get("status") or "")[:40],
            "tmdb": m.get("moviedb_id") if isinstance(m.get("moviedb_id"), int) else None,
            "trailers": [t["source"] for t in rows(m.get("trailers")) if re.fullmatch(r"[\w-]{6,20}", str(t.get("source")))][:3],
            "poster": poster_of({**m, "id": mid}, "large"),
            "bg": https_url(m.get("background")),
            "logo": https_url(m.get("logo")),
        })
        if kind == "series":
            eps = []
            for v in rows(m.get("videos")):
                s, e = v.get("season"), v.get("episode", v.get("number"))
                if not isinstance(s, int) or not isinstance(e, int):
                    continue
                eps.append({"s": s, "e": e, "name": str(v.get("name") or v.get("title") or f"Episode {e}")[:200],
                            "at": iso_ts(v.get("released") or v.get("firstAired")) if (v.get("released") or v.get("firstAired")) else None,
                            "thumb": https_url(v.get("thumbnail")), "text": str(v.get("overview") or v.get("description") or "")[:600],
                            "rating": str(v.get("rating") or "") if v.get("rating") not in (0, "0", None) else ""})
            eps.sort(key=lambda x: (x["s"] == 0, x["s"], x["e"]))
            uniq, seen = [], set()
            for ep in eps:
                if (ep["s"], ep["e"]) not in seen:
                    seen.add((ep["s"], ep["e"]))
                    uniq.append(ep)
            out["episodes"] = uniq
        return out
    return cache.get(("meta", kind, mid), (3 * 3600 if kind == "series" else 24 * 3600), run, force)


def aired(ep, now=None):
    return ep.get("at") is not None and ep["at"] <= (now or time.time())


# --------------------------------------------------------------- TVmaze ----

def airing():
    """Episodes of known shows that aired today and yesterday on US TV and streaming, most-followed first."""
    def run():
        today = datetime.now(us_eastern()).date()
        jobs = [pool.submit(fetch_json, f"https://api.tvmaze.com/schedule?country=US&date={d}") for d in (today, today - timedelta(days=1))]
        jobs += [pool.submit(fetch_json, f"https://api.tvmaze.com/schedule/web?date={d}") for d in (today, today - timedelta(days=1))]
        best = {}
        for job in jobs:
            try:
                found = job.result()
            except Upstream as e:
                log(f"[tvmaze] {e}")
                continue
            for ep in rows(found):
                show = ep.get("show") or (ep.get("_embedded") or {}).get("show") or {}
                if not isinstance(show, dict):
                    continue
                imdb = str((show.get("externals") or {}).get("imdb") or "")
                weight = show.get("weight") or 0
                if not IMDB.fullmatch(imdb) or weight < 75 or show.get("language") not in ("English", None):
                    continue
                if show.get("type") in ("News", "Sports", "Talk Show", "Game Show", "Award Show"):
                    continue
                net = (show.get("network") or show.get("webChannel") or {}).get("name") or ""
                item = {"id": imdb, "type": "series", "name": str(show.get("name") or "")[:200],
                        "poster": f"https://images.metahub.space/poster/medium/{imdb}/img",
                        "s": ep.get("season"), "e": ep.get("number"), "ep": str(ep.get("name") or "")[:200],
                        "net": net[:60], "at": iso_ts(ep.get("airstamp")) if ep.get("airstamp") else None, "w": weight}
                old = best.get(imdb)
                if not old or (item["s"] or 0, item["e"] or 0) > (old["s"] or 0, old["e"] or 0):
                    best[imdb] = item
        if not best:
            raise Upstream("TVmaze gave nothing")
        return sorted(best.values(), key=lambda x: (-x["w"], -(x["at"] or 0)))[:40]
    return cache.get(("airing",), 3600, run)


# --------------------------------------------------------------- sports ----
# Live games and 24/7 channels from ppv.st's public list (api.ppv.st/api/streams): every event has
# start and end times, a poster, and an embed player plus alternative feeds. Scores come from ESPN's
# public scoreboard, matched to an event by its two team names and its start time.

PPV = "https://api.ppv.st/api/streams"
SPORT_ICONS = {"American Football": "🏈", "Basketball": "🏀", "Football": "⚽", "Ice Hockey": "🏒", "Baseball": "⚾",
               "Wrestling": "🤼", "Combat Sports": "🥊", "Fighting": "🥊", "Tennis": "🎾", "Cricket": "🏏", "Rugby": "🏉",
               "Australian Football": "🏉", "Motorsport": "🏎️", "Golf": "⛳", "24/7 Streams": "📺", "Miscellaneous": "🎟️"}
ESPN = "https://site.api.espn.com/apis/site/v2/sports"
ESPN_LEAGUES = {   # ppv.st tag -> ESPN scoreboard path (and extra query)
    "NFL": "football/nfl", "College Football": "football/college-football?groups=80&limit=300",
    "NBA": "basketball/nba", "WNBA": "basketball/wnba", "College Basketball": "basketball/mens-college-basketball?groups=50&limit=400",
    "NHL": "hockey/nhl", "MLB": "baseball/mlb", "MLS": "soccer/usa.1",
    "Premier League": "soccer/eng.1", "LaLiga": "soccer/esp.1", "Serie A": "soccer/ita.1", "Bundesliga": "soccer/ger.1",
    "Ligue 1": "soccer/fra.1", "Eredivisie": "soccer/ned.1", "Champions League": "soccer/uefa.champions",
    "Europa League": "soccer/uefa.europa", "Conference League": "soccer/uefa.europa.conf", "FA Cup": "soccer/eng.fa",
    "Liga MX": "soccer/mex.1",
}


def us_eastern(ts=None):
    """US Eastern time at `ts` (now by default): EDT from the second Sunday of March 2:00 to the first Sunday of
    November 2:00, EST otherwise (the US rule since 2007). Worked out here, so no tz database is needed."""
    ts = time.time() if ts is None else ts
    year = datetime.fromtimestamp(ts, timezone.utc).year

    def sunday(month, nth):
        return 1 + (6 - datetime(year, month, 1).weekday()) % 7 + 7 * (nth - 1)
    starts = datetime(year, 3, sunday(3, 2), 7, tzinfo=timezone.utc).timestamp()   # 2:00 EST
    ends = datetime(year, 11, sunday(11, 1), 6, tzinfo=timezone.utc).timestamp()   # 2:00 EDT
    return timezone(timedelta(hours=-4 if starts <= ts < ends else -5))


def https_url(value):
    value = str(value or "")
    return value if value.startswith("https://") and not CONTROL.search(value) and len(value) < 600 else ""


def ppv_events():
    def run():
        data = fetch_json(PPV, headers={"User-Agent": BROWSER_UA}, timeout=20)
        now, out = time.time(), []
        for cat in rows(data.get("streams")):
            cname = str(cat.get("category") or "Other")[:40]
            for s in rows(cat.get("streams")):
                iframe = https_url(s.get("iframe"))
                if not iframe or not isinstance(s.get("id"), int):
                    continue
                always = bool(s.get("always_live") or cat.get("always_live"))
                starts, ends = (v if isinstance(v, (int, float)) and not isinstance(v, bool) else 0
                                for v in (s.get("starts_at"), s.get("ends_at")))
                if not always and ends and ends < now - 1800:
                    continue
                feeds = [{"name": str(s.get("source_tag") or "Main")[:60], "iframe": iframe}]
                for sub in rows(s.get("substreams")):
                    if https_url(sub.get("iframe")) and sub.get("iframe") != iframe:
                        feeds.append({"name": str(sub.get("source_tag") or sub.get("name") or "Alt")[:60], "iframe": sub["iframe"]})
                out.append({"id": s["id"], "name": str(s.get("name") or "")[:160], "sport": cname, "icon": SPORT_ICONS.get(cname, "🏟️"),
                            "league": str(s.get("tag") or "")[:40], "poster": https_url(s.get("poster")),
                            "starts": starts if not always else 0, "ends": ends if not always else 0, "always": always,
                            "live": always or (starts <= now <= (ends or starts + 4 * 3600)),
                            "viewers": int(s["viewers"]) if str(s.get("viewers") or "").isdigit() else 0, "feeds": feeds[:8]})
        if not out:
            raise Upstream("ppv.st listed nothing")
        return out
    return cache.get(("ppv",), 60, run)


def plain_name(text):
    import unicodedata
    text = unicodedata.normalize("NFKD", str(text)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9 ]+", " ", re.sub(r"\b(fc|cf|sc|afc|ac|the|club|de|of)\b", " ", text)).split()


def espn_board(path, day):
    """One ESPN scoreboard (one league, one US Eastern day), shaped for matching."""
    def run():
        league, _, extra = path.partition("?")
        url = f"{ESPN}/{league}/scoreboard?dates={day}" + (f"&{extra}" if extra else "")
        data = fetch_json(url, timeout=15)
        games = []
        for ev in rows(data.get("events")):
            comp = (rows(ev.get("competitions")) or [{}])[0]
            st = (comp.get("status") or ev.get("status") or {}).get("type") or {}
            teams = []
            for c in rows(comp.get("competitors")):
                t = c.get("team") if isinstance(c.get("team"), dict) else {}
                names = [plain_name(t.get(k) or "") for k in ("displayName", "shortDisplayName")]
                teams.append({"abbr": str(t.get("abbreviation") or "")[:6], "score": str(c.get("score") or ""), "home": c.get("homeAway") == "home",
                              "logo": https_url(t.get("logo")), "names": [n for n in names if n]})
            if len(teams) == 2:
                games.append({"at": iso_ts(ev.get("date")) or 0, "state": st.get("state") or "", "detail": str(st.get("shortDetail") or "")[:40], "teams": teams})
        return games
    return cache.get(("espn", path, day), 25, run)


def side_matches(side, team):
    """'Hamburg SV' ~ 'Hamburg', 'Viking FK' ~ 'Viking', 'Miami Heat' ~ 'Miami Heat'; never by city alone."""
    w = " " + " ".join(plain_name(side)) + " "
    if len(w.strip()) < 3:
        return False
    for n in team["names"]:
        n = " " + " ".join(n) + " "
        if len(n.strip()) >= 3 and (n in w or w in n):
            return True
    return False


def score_for(ev):
    """The ESPN score for a ppv.st event, or None (never raises: one odd board must not cost the whole list)."""
    try:
        return _score_for(ev)
    except Exception as e:   # noqa: BLE001
        log(f"[scores] {ev.get('league')}: {type(e).__name__}: {str(e)[:120]}")
        return None


def _score_for(ev):
    path = ESPN_LEAGUES.get(ev["league"])
    if not path or ev["always"] or not ev["starts"]:
        return None
    sides = re.split(r"\s+(?:vs\.?|v\.?|at|@)\s+", ev["name"], maxsplit=1, flags=re.I)
    if len(sides) != 2:
        return None
    day = datetime.fromtimestamp(ev["starts"], us_eastern(ev["starts"])).strftime("%Y%m%d")
    try:
        games = espn_board(path, day)
    except Upstream:
        return None
    for g in games:
        if abs(g["at"] - ev["starts"]) > 6 * 3600:
            continue
        a, b = g["teams"]
        if (side_matches(sides[0], a) and side_matches(sides[1], b)) or (side_matches(sides[0], b) and side_matches(sides[1], a)):
            away, home = (a, b) if b["home"] else (b, a)
            return {"state": g["state"], "detail": g["detail"],
                    "away": {"abbr": away["abbr"], "score": away["score"], "logo": away["logo"]},
                    "home": {"abbr": home["abbr"], "score": home["score"], "logo": home["logo"]}}
    return None


def sports(with_scores=True):
    events = ppv_events()
    now = time.time()
    out = [dict(e) for e in events]
    if with_scores:
        # scores for what is on now or starts within the hour (ESPN boards are cached for 25 s)
        wanted = [e for e in out if not e["always"] and e["starts"] and e["starts"] - 3600 <= now <= (e["ends"] or e["starts"] + 5 * 3600)]
        # A slow ESPN costs at most a few seconds: games whose score is not in by then go without one.
        scores = gather({i: pool.submit(score_for, e) for i, e in enumerate(wanted)}, 6)
        for i, sc in scores.items():
            wanted[i]["score"] = sc
    out.sort(key=lambda e: (not e["live"], e["always"], e["starts"] or 0, -e["viewers"]))
    return out


# ------------------------------------------------------------- players ----
# Placeholders: {imdb} {tmdb} {s} {e} {t} (seconds to start at) {color} (accent, hex without #).
# "events": the player posts its position to the page (VidLink / VidFast / Videasy style).
# Players get no Referer by default. Sandboxing them (no pop-ups, no navigating the page away) is a
# per-browser switch in the page, off by default because most players refuse to play sandboxed.
# "sandbox": false keeps one out of the sandbox even with that switch on; "referrer": "origin"
# (or another policy below) is for one that wants to know which site embeds it.
REFERRER_POLICIES = ("no-referrer", "origin", "strict-origin", "strict-origin-when-cross-origin")

DEFAULT_PROVIDERS = [
    {"id": "vidlink", "name": "VidLink", "needs": "tmdb", "events": True,
     "movie": "https://vidlink.pro/movie/{tmdb}?primaryColor={color}&autoplay=true&startAt={t}",
     "tv": "https://vidlink.pro/tv/{tmdb}/{s}/{e}?primaryColor={color}&autoplay=true&nextbutton=false&startAt={t}"},
    {"id": "vidsrc", "name": "VidSrc", "needs": "imdb",
     "movie": "https://vidsrc.to/embed/movie/{imdb}",
     "tv": "https://vidsrc.to/embed/tv/{imdb}/{s}/{e}"},
    {"id": "2embed", "name": "2Embed", "needs": "imdb",
     "movie": "https://www.2embed.cc/embed/{imdb}",
     "tv": "https://www.2embed.cc/embedtv/{imdb}&s={s}&e={e}"},
    {"id": "vidfast", "name": "VidFast", "needs": "imdb", "events": True,
     "movie": "https://vidfast.vc/movie/{imdb}?autoPlay=true&theme={color}&startAt={t}",
     "tv": "https://vidfast.vc/tv/{imdb}/{s}/{e}?autoPlay=true&theme={color}&nextButton=false&autoNext=false&startAt={t}"},
    {"id": "videasy", "name": "Videasy", "needs": "tmdb", "events": True,
     "movie": "https://player.videasy.net/movie/{tmdb}?color={color}&progress={t}",
     "tv": "https://player.videasy.net/tv/{tmdb}/{s}/{e}?color={color}&progress={t}&nextEpisode=false&autoplayNextEpisode=false"},
    {"id": "vidsrccc", "name": "VidSrc.cc", "needs": "imdb",
     "movie": "https://vidsrc.cc/v2/embed/movie/{imdb}?autoPlay=true",
     "tv": "https://vidsrc.cc/v2/embed/tv/{imdb}/{s}/{e}?autoPlay=true&autoPlayNextEpisode=false"},
    {"id": "vidsrcsu", "name": "VidSrc.su", "needs": "tmdb",
     "movie": "https://vidsrc.su/embed/movie/{tmdb}",
     "tv": "https://vidsrc.su/embed/tv/{tmdb}/{s}/{e}"},
    {"id": "multiembed", "name": "MultiEmbed", "needs": "imdb",
     "movie": "https://multiembed.mov/?video_id={imdb}",
     "tv": "https://multiembed.mov/?video_id={imdb}&s={s}&e={e}"},
]


def parse_providers(raw):
    data = json.loads(raw.decode("utf-8-sig"))
    out = []
    for p in rows(data.get("providers") if isinstance(data, dict) else data):
        if not re.fullmatch(r"[\w-]{1,30}", str(p.get("id"))):
            continue
        if not all(str(p.get(k, "")).startswith("https://") for k in ("movie", "tv")):
            continue
        out.append({"id": p["id"], "name": str(p.get("name") or p["id"])[:40], "needs": "tmdb" if p.get("needs") == "tmdb" else "imdb",
                    "events": bool(p.get("events")), "movie": p["movie"], "tv": p["tv"], "off": bool(p.get("off")),
                    **({"sandbox": p["sandbox"]} if isinstance(p.get("sandbox"), bool) else {}),
                    **({"referrer": p["referrer"]} if p.get("referrer") in REFERRER_POLICIES else {})})
    if not out:
        raise ValueError("no usable providers")
    return out


provider_file = WatchedFile(STATE / "providers.json", parse_providers, None)
provider_health = {}   # id -> {"ok": bool, "at": ts, "ms": int}


def providers():
    rows = provider_file.get() or DEFAULT_PROVIDERS
    return [{**p, "health": provider_health.get(p["id"])} for p in rows if not p.get("off")]


def fill_template(template, **values):
    """A player URL from its template, the same way the page builds it (buildUrl in index.html): unknown
    placeholders become empty, and a startAt=0 / progress=0 is dropped."""
    url = re.sub(r"\{(\w+)\}", lambda m: str(values.get(m.group(1), "")), template)
    return re.sub(r"([?&])(startAt|progress)=0(&|$)", lambda m: m.group(1) if m.group(3) else "", url, count=1)


def check_providers():
    """Every few hours: does each player answer for a well-known film from this PC? A hint for ordering, nothing more
    (the viewer's own network loads the player, and some names do not resolve here but do elsewhere)."""
    while True:
        try:
            check_providers_once()
        except Exception as e:   # noqa: BLE001 - the thread must outlive one bad pass
            log(f"[players] check failed: {type(e).__name__}: {str(e)[:160]}")
        time.sleep(3 * 3600)


def check_providers_once():
    for p in providers():
        url = fill_template(p["movie"], imdb="tt1375666", tmdb=27205, s=1, e=1, t=0, color="d97757")
        for again in (True, False):   # down only after a second try: a title kept on this player then opens on another
            started = time.monotonic()
            try:
                # Not followed, and only the start is read: a redirect counts as an answer (to wherever it points).
                status, body = fetch(url, timeout=12, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"},
                                     limit=PROBE_MAX, follow=False, truncate=True)
                ok = 300 <= status < 400 or (200 <= status < 300 and len(body) > 600 and b"Redirecting..." not in body[:2000])
            except Upstream:
                ok = False
            if ok or not again:
                break
            time.sleep(5)
        provider_health[p["id"]] = {"ok": ok, "at": int(time.time()), "ms": int((time.monotonic() - started) * 1000)}
    log("[players] " + " ".join(f"{k}:{'ok' if v['ok'] else 'down'}" for k, v in provider_health.items()))


# ------------------------------------------------- list and progress ----

# In PostgreSQL since 2026-12-09 (list.json / progress.json before; tables list_items and progress, one row per title).
DB = sphere_pg.Db("west", ROOT, [sphere_pg.kv_table_sql("list_items") + "; " + sphere_pg.kv_table_sql("progress"),
                                 sphere_pg.kv_table_sql("page_reports"), sphere_pg.kv_table_sql("watch")],
                  lambda text: Problem(503, text), log, STATE)
my_list = sphere_pg.KV(DB, "list_items", "list.json")   # id -> {type, name, poster, year, at}
progress = sphere_pg.KV(DB, "progress", "progress.json")   # the document of before December 2026, see WatchStore


class WatchStore:
    """id -> {type, name, poster, bg, year, server (see set_server), and the fields of watch_state.py}, in the table `watch`.

    The table `progress` of the version before gets the old fields in the same transaction, so that version can be
    put back at any time and goes on from there. Both rows then carry the same updated_at; when they differ, the old
    version wrote last (before this one existed, during a rollout, after a rollback) and what it changed is taken
    in. That is the whole migration: nothing runs at start and nothing is deleted."""

    def __init__(self, db, old):
        self.db, self.old, self.files = db, old, sphere_pg.KV(db, "watch", "watch.json")

    @staticmethod
    def _load(new, old, foreign, wrote=None):
        doc = new if new is not None else watch_state.blank()
        if old and (foreign or new is None):
            doc = watch_state.adopt_old(doc, old, wrote and min(wrote, now_ms()))   # the database's clock may be ahead
            doc.update({k: old[k] for k in ("type", "name", "poster", "bg", "year") if old.get(k)})
        return doc

    @staticmethod
    def _old(doc):
        return {**{k: doc.get(k) or "" for k in ("type", "name", "poster", "bg", "year")}, **watch_state.to_old(doc)}

    def get(self, key):
        """The document, or None."""
        if not self.db.enabled:
            new, old = self.files.get(key), self.old.get(key)
            return self._load(new, old, False) if new or old else None
        return self._read(" where coalesce(w.key, p.key) = %s", (key,)).get(key)

    def all(self):
        if not self.db.enabled:
            new, old = self.files.all(), self.old.all()
            return {k: self._load(new.get(k), old.get(k), False) for k in {**old, **new}}
        return self._read("", ())

    def _read(self, where, args):
        with self.db.conn() as c:
            rows = c.execute("select coalesce(w.key, p.key), w.value, p.value, w.updated_at is distinct from p.updated_at, "
                             "(extract(epoch from p.updated_at) * 1000)::bigint "
                             "from watch w full join progress p on p.key = w.key" + where, args).fetchall()
        return {row[0]: self._load(*row[1:]) for row in rows}

    def change(self, key, fn):
        """fn(doc) changes one title's document (a blank one when there is none) and returns a result."""
        if not self.db.enabled:
            def go(new):
                doc = self._load(dict(new) or None, self.old.get(key), False)
                result = fn(doc)
                new.clear()
                if doc.get("type"):
                    new.update(doc)
                    self.old.put(key, self._old(doc))
                return result
            return self.files.change_one(key, go)
        with self.db.conn() as c:
            # One change of a title at a time, also its very first one; the old version locks only the row in
            # `progress`, so there has to be one.
            c.execute("select pg_advisory_xact_lock(%s, hashtext(%s))", (self.files.key_lock, key))
            c.execute("insert into progress (key, value) values (%s, '{}') on conflict (key) do nothing", (key,))
            old = c.execute("select value, updated_at, (extract(epoch from updated_at) * 1000)::bigint "
                            "from progress where key = %s for update", (key,)).fetchone()
            new = c.execute("select value, updated_at from watch where key = %s", (key,)).fetchone()
            doc = self._load(new and new[0], old and old[0], bool(old and new and old[1] != new[1]),
                             old and old[2])
            result = fn(doc)
            if doc.get("type"):   # else nothing is known of this title and nothing was put in
                for table, value in (("progress", self._old(doc)), ("watch", doc)):
                    c.execute(f"insert into {table} (key, value, updated_at) values (%s, %s, now()) on conflict (key) "
                              "do update set value = excluded.value, updated_at = excluded.updated_at",
                              (key, sphere_pg.Jsonb(value)))
            else:
                c.execute("delete from progress where key = %s and value = '{}'", (key,))
            return result


watch = WatchStore(DB, progress)


def _record_error(sql, params):
    if not DB.ready.is_set():
        raise ConnectionError("not ready")
    with DB.pool.connection(timeout=3) as c:
        c.execute(sql, params or None)


# Unhandled errors, one row per distinct problem (table sphere_errors, read by Nova). See sphere_errors.py.
ERRORS = Errors("west", _record_error if DB.pool else None, build=build_info(ROOT).get("commit"), root=ROOT,
                spool=STATE / "errors.spool")
# The fixed paths an error is recorded under; any other is "/other", so nothing a visitor typed is stored.
ERROR_ROUTES = {f"/api/{name}" for name in (
    "about", "airing", "calendar", "catalog", "continue", "genres", "hide", "library", "like", "list", "me", "meta", "progress",
    "providers", "search", "seen", "server", "sports", "tvstat")} | {"/", "/login", "/healthz", "/livez", "/csp-report"}


def summary_of(m):
    return {"type": m["type"], "name": m["name"], "poster": m.get("poster") or "", "bg": m.get("bg") or "", "year": m.get("year") or ""}


def title_info(kind, mid):
    """(meta or None, card summary) for a save. With the source down and nothing cached, the summary stored before
    (or the bare id) stands in, so an outage never costs a saved position; the next save fills it in again."""
    try:
        m = meta(kind, mid)
        return m, summary_of(m)
    except Upstream as e:
        log(f"[save] {mid}: {e}; saved with the stored summary")
        old = watch.get(mid) or my_list.get(mid) or {}
        return None, {"type": kind, "name": str(old.get("name") or mid), "poster": old.get("poster") or "",
                      "bg": old.get("bg") or "", "year": old.get("year") or ""}


def set_listed(kind, mid, on):
    if on:
        _, summary = title_info(kind, mid)
        my_list.put(mid, {**summary, "at": int(time.time())})
    else:
        my_list.delete(mid)
    return {"ok": True, "listed": on}


def now_ms():
    return int(time.time() * 1000)


def unit_of(kind, s, e):
    return "movie" if kind == "movie" else f"{s}:{e}"


def when(age=0):
    """The server's time of something that happened `age` ms ago. A page sends how long ago, never its clock's time:
    clocks differ between devices, and a report can wait in the page's outbox for days."""
    return now_ms() - int(min(max(age, 0), 60 * 86400_000))


def record(kind, mid, s, e, t=0, d=0, ended=False, opened=False, age=0, sid="", n=0):
    """A player was opened, or where playback is (watch_state.py has the rules)."""
    _, summary = title_info(kind, mid)
    unit = unit_of(kind, s, e)

    def go(doc):
        doc.update(summary)
        stamp = {"at": when(age), "sid": sid, "n": n}
        watch_state.apply(doc, {"do": "open", "unit": unit, **stamp} if opened else
                          {"do": "play", "unit": unit, "t": round(t, 1), "d": round(d, 1), "ended": ended, **stamp})
        return {"ok": True, "done": watch_state.done(doc, unit), "seen": list(doc["seen"])}
    return watch.change(mid, go)


def set_seen(kind, mid, s, e, on, upto=False, age=0):
    """Mark one episode (or the movie) watched or not; `upto` also marks every aired episode before it (needs the
    episode list: with the source down only the one episode is marked)."""
    m, summary = title_info(kind, mid)
    units = [unit_of(kind, s, e)]
    if kind == "series" and upto and m:
        units = [unit_of(kind, x["s"], x["e"]) for x in m.get("episodes", [])
                 if x["s"] > 0 and (x["s"], x["e"]) <= (s, e) and aired(x)] or units

    def go(doc):
        doc.update(summary)
        watch_state.apply(doc, {"do": "seen" if on else "unseen", "units": units, "at": when(age)})
        return {"ok": True, "seen": list(doc["seen"]), **places(kind, doc, m)}
    return watch.change(mid, go)


def set_server(kind, mid, server_id, well=False, age=0, sid="", n=0):
    """Keep the player ("server") picked for this title. `well`: the check found it well when it was picked; only
    then does it count when the check calls it down later. The newest pick wins; it is no progress and moves nothing."""
    if server_id not in [p["id"] for p in providers()]:
        raise Problem(400, "Unknown server")
    _, summary = title_info(kind, mid)

    def go(doc):
        doc.update(summary)
        pick = {"id": server_id, "well": well, "at": when(age), "sid": sid, "n": n}
        if watch_state._newer(doc.get("server"), pick):
            doc["server"] = pick
        return {"ok": True}
    return watch.change(mid, go)


def hide(mid):
    watch.change(mid, lambda doc: watch_state.apply(doc, {"do": "hide", "at": max(now_ms(), doc["at"])}))
    return {"ok": True}


def next_up(doc, eps, now):
    """(episode to play, how many aired this week after the last watched one) for a series, or (None, 0)."""
    known = {unit_of("series", x["s"], x["e"]): x for x in eps}
    out = [unit for unit, x in known.items() if x["s"] > 0 and aired(x, now)]
    # An extra (season 0) is offered only while it is under way; "opened" alone is enough for a regular episode.
    can = [unit for unit, x in known.items() if x["s"] > 0 or watch_state.place(doc, unit)[0]]
    unit = watch_state.up_next(doc, out, can)
    if not unit:
        return None, 0
    fresh = 0
    if not (doc["last"] and doc["last"]["unit"] == unit):   # the count is of new episodes only
        fresh = sum(1 for u in out[out.index(unit):] if now - known[u]["at"] < 8 * 86400 and not watch_state.watched(doc, u))
    return known[unit], fresh


def places(kind, doc, m):
    """What a title page needs to know: {"up": what its main button plays, "places": {unit: [seconds, length]},
    "ages": {unit: ms since anything was heard of it, for the 30 latest}}. A page with a report of its own that could
    not be sent yet compares ages, so an old one does not win from what another device did since."""
    kept = {unit: [t, d] for unit in doc["pos"] for t, d in [watch_state.place(doc, unit)] if t}
    up = None
    if kind == "movie":
        t, d = watch_state.place(doc, "movie")
        up = {"s": 0, "e": 0, "t": t, "d": d}
    elif m and (ep := next_up(doc, m.get("episodes", []), time.time())[0]):
        t, d = watch_state.place(doc, unit_of(kind, ep["s"], ep["e"]))
        up = {"s": ep["s"], "e": ep["e"], "t": t, "d": d}
    heard = {**doc["unseen"], **doc["seen"]}
    for unit, p in doc["pos"].items():
        heard[unit] = max(p["at"], heard.get(unit, 0))
    now = now_ms()
    ages = {unit: now - heard[unit] for unit in sorted(heard, key=heard.get, reverse=True)[:30]}
    # Without the episode list nobody can say what comes next: "up" is left out, and the page works it out.
    return {**({"up": up} if m or kind == "movie" else {}), "places": kept, "ages": ages}


def continue_watching():
    now, out = time.time(), []
    entries = sorted(((k, v) for k, v in watch.all().items() if v.get("type") and not watch_state.hidden(v)),
                     key=lambda kv: -kv[1]["at"])[:40]
    # At most ~10 s on a cold cache: a title whose lookup is late uses the copy kept from before (or waits for next time).
    series = gather({k: bulk.submit(meta, "series", k) for k, v in entries if v.get("type") == "series"}, 10,
                    lambda k: cache.peek(("meta", "series", k)))
    for mid, v in entries:
        base = {"id": mid, "type": v["type"], "name": v.get("name", ""), "poster": v.get("poster", ""), "bg": v.get("bg", ""),
                "at": v["at"] // 1000}
        if v["type"] == "movie":
            if watch_state.up_next(v, ["movie"]):
                t, d = watch_state.place(v, "movie")
                out.append({**base, "t": t, "d": d})
            continue
        m = series.get(mid)
        if not m:
            continue
        ep, new = next_up(v, m.get("episodes", []), now)
        if not ep:
            continue
        t, d = watch_state.place(v, unit_of("series", ep["s"], ep["e"]))
        out.append({**base, "s": ep["s"], "e": ep["e"], "ep": ep["name"], "thumb": ep.get("thumb", ""), "t": t, "d": d if t else 0,
                    "new": new, "fresh": bool(ep.get("at") and now - ep["at"] < 8 * 86400)})
    return out


def calendar():
    """Episodes of the shows on your list or in your history, from two weeks back to six weeks ahead."""
    now = time.time()
    data, listed = watch.all(), my_list.snapshot()
    ids = {k for k, v in listed.items() if v.get("type") == "series"}
    ids |= {k for k, v in data.items() if v.get("type") == "series" and not watch_state.hidden(v)}
    metas = gather({k: bulk.submit(meta, "series", k) for k in list(ids)[:80]}, 15, lambda k: cache.peek(("meta", "series", k)))
    out = []
    for mid, m in metas.items():
        seen = (data.get(mid) or {}).get("seen") or {}
        for x in m.get("episodes", []):
            if x["s"] > 0 and x.get("at") and now - 14 * 86400 <= x["at"] <= now + 42 * 86400:
                out.append({"id": mid, "name": m["name"], "poster": m.get("poster", ""), "s": x["s"], "e": x["e"], "ep": x["name"],
                            "at": x["at"], "thumb": x.get("thumb", ""), "seen": f"{x['s']}:{x['e']}" in seen})
    out.sort(key=lambda x: x["at"])
    return out


def library():
    data, listed = watch.all(), my_list.snapshot()
    items = [{"id": k, **v, "listed": True} for k, v in listed.items()]
    history = []
    for k, v in data.items():
        if not v.get("type"):
            continue
        history.append({"id": k, "type": v["type"], "name": v.get("name", ""), "poster": v.get("poster", ""), "year": v.get("year", ""),
                        "at": v["at"] // 1000, "watched": len(v["seen"]), "done": watch_state.watched(v, "movie"), "listed": k in listed})
    items.sort(key=lambda x: -x.get("at", 0))
    history.sort(key=lambda x: -x.get("at", 0))
    return {"list": items, "history": history}


def state_of(kind, mid, m=None):
    """The owner's side of a title page. s, e, t, d (the last episode opened and its place) are for pages loaded
    before December 2026 that are still open."""
    doc = watch.get(mid) or watch_state.blank()
    last = doc["last"]["unit"] if doc["last"] else None
    s, _, e = (last or "").partition(":")
    t, d = watch_state.place(doc, last) if last else (0, 0)
    pick = doc.get("server")
    return {"server": pick and {"id": pick["id"], "well": pick["well"]},
            "listed": my_list.get(mid) is not None, "seen": list(doc["seen"]), **places(kind, doc, m),
            "s": int(s) if e else (0 if last else None), "e": int(e) if e else (0 if last else None), "t": t, "d": d}


# -------------------------------------------------------------- server ----

PAGE_CSS = """:root{color-scheme:dark}*{box-sizing:border-box}
body{margin:0;min-height:100dvh;display:grid;place-items:center;padding:16px;background:#1b1a18;color:#ece8e1;
font:15px/1.5 ui-sans-serif,-apple-system,"Segoe UI",Inter,Roboto,sans-serif;-webkit-font-smoothing:antialiased}
main{width:min(100%,380px);background:#22211e;border:1px solid #3a3834;border-radius:16px;padding:28px 24px;text-align:center}
.logo{width:56px;height:56px;margin:0 auto 14px;display:block}
h1{font-size:20px;margin:0 0 6px;letter-spacing:-.2px}p{margin:0 0 20px;color:#b8b2a8;font-size:14px}
a.btn{display:flex;align-items:center;justify-content:center;gap:10px;padding:12px 16px;border-radius:10px;
background:#ece8e1;color:#1b1a18;font-weight:600;text-decoration:none}"""


def message_page(title, text, link, label):
    esc = lambda v: str(v).replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;").replace('"', "&quot;")  # noqa: E731
    icon = (WEB / "icon.svg").read_text("utf-8").replace("<svg ", '<svg class="logo" ', 1)
    return (f'<!doctype html><html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, '
            f'initial-scale=1"><meta name="robots" content="noindex, nofollow"><meta name="theme-color" content="#1b1a18">'
            f'<title>{esc(title)} · West</title><link rel="icon" href="/icon.svg"><style>{PAGE_CSS}</style></head><body><main>{icon}'
            f'<h1>{esc(title)}</h1><p>{esc(text)}</p><a class="btn" href="{esc(link)}">{esc(label)}</a></main></body></html>')


APP_PATHS = re.compile(r"^/(?:search|browse|calendar|library|sports|sports/watch/\d{1,9}|(?:movie|series)/tt\d{1,10}|watch/(?:movie/tt\d{1,10}|series/tt\d{1,10}/\d{1,3}/\d{1,4}))?/?$")

# Text answers (pages, scripts, JSON) go out gzipped to whoever accepts it: the tunnel carries a quarter of the bytes.
GZIP_TYPES = ("text/", "application/json", "application/manifest+json", "image/svg+xml")
GZIP_MIN = 1024   # below this the saving is not worth the header


def gzip_ok(content_type):
    return content_type.startswith(GZIP_TYPES)


def accepts_gzip(headers):
    for part in headers.get("Accept-Encoding", "").lower().split(","):
        name, _, q = part.strip().partition(";")
        if name.strip() in ("gzip", "x-gzip"):
            return q.replace(" ", "") not in ("q=0", "q=0.0", "q=0.00", "q=0.000")
    return False


# Files are kept in memory with an ETag (and gzipped once, when that is smaller), and read again only when
# they change on disk.
_assets, _assets_lock = {}, threading.Lock()


def asset(path):
    """(body, etag, gzipped body or None) of a file, or None when it is missing."""
    found = _assets.get(path)
    if found is None:
        def parse(raw):
            packed = gzip.compress(raw, 9, mtime=0) if len(raw) >= GZIP_MIN else raw
            return raw, '"' + hashlib.blake2b(raw, digest_size=12).hexdigest() + '"', packed if len(packed) < len(raw) else None
        with _assets_lock:
            found = _assets.setdefault(path, WatchedFile(path, parse))
    return found.get()


TV_SEEN = set()
TV_STAT = []   # when the last few "[tv] play" lines were logged (no more than 40 in ten minutes)
_csp_memo = {}
INLINE_SCRIPT = re.compile(rb"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def app_csp(raw, etag):
    # Browsers hash a script as parsed, with CRLF and CR line ends turned into LF: hashing the raw bytes of a CRLF
    # copy (an image built from a Windows checkout) blocks every inline script and leaves a blank page.
    csp = _csp_memo.get(etag)
    if csp is None:
        texts = (s.replace(b"\r\n", b"\n").replace(b"\r", b"\n") for s in INLINE_SCRIPT.findall(raw))
        csp = APP_CSP.format(watch=WATCH_PARTY, hashes=" ".join(f"'sha256-{base64.b64encode(hashlib.sha256(s).digest()).decode()}'" for s in texts))
        _csp_memo.clear()   # one version of the page at a time
        _csp_memo[etag] = csp
    return csp


# ---- the page's own health ----
# A page whose scripts the browser refuses still answers 200, so /healthz alone said nothing when a CSP mismatch left
# the page blank (2026-12-10). The CSP asks browsers to report what it blocks (report-uri, with a sample of the
# script); a report counts only when the sample is the start of one of this page's own inline scripts (not an
# extension's) under the policy served now. It is kept in the database, so every pod's /healthz says ok: false until
# a deploy changes the policy, and the monitor shows the site as degraded.
PAGE_REPORTS = sphere_pg.KV(DB, "page_reports")
PAGE_REPORT_DAYS = 2
_page_seen = {"at": 0.0, "value": None, "wrote": 0.0}


def _squash(text):
    return " ".join(str(text).split())


def page_policy():
    found = asset(WEB / "index.html")
    return (found[0], app_csp(found[0], found[1])) if found else (b"", "")


def own_script_blocked(report):
    """What to keep from a CSP report that says one of this page's own inline scripts was blocked, else None."""
    if not isinstance(report, dict):
        return None
    directive = str(report.get("effective-directive") or report.get("violated-directive") or "")
    sample = _squash(report.get("script-sample") or "")
    if str(report.get("blocked-uri") or "") != "inline" or not directive.startswith("script-src") or len(sample) < 8:
        return None
    raw, policy = page_policy()
    if not policy or _squash(report.get("original-policy") or "") != _squash(policy):
        return None   # an old copy of the page in some tab, or not our policy at all
    texts = (_squash(s.replace(b"\r\n", b"\n").replace(b"\r", b"\n").decode("utf-8", "replace"))[:400]
             for s in INLINE_SCRIPT.findall(raw))
    if not any(t.startswith(sample) for t in texts):
        return None
    page = urlsplit(str(report.get("document-uri") or "")).path[:200]
    return {"at": int(time.time() * 1000), "policy": hashlib.sha256(policy.encode()).hexdigest(), "page": page,
            "sample": sample[:40]}


def note_page_report(data):
    found = own_script_blocked(data.get("csp-report") if isinstance(data, dict) else None)
    if not found or time.monotonic() - _page_seen["wrote"] < 60:
        return
    _page_seen["wrote"] = time.monotonic()
    log(f"[page] a browser blocked this page's own script ({found['page'] or '/'}: {found['sample']!r})")
    try:
        PAGE_REPORTS.put("blocked", found)
        _page_seen["at"] = 0.0
    except Exception as e:   # noqa: BLE001 - the log line above still says it
        log(f"[page] could not keep the report: {type(e).__name__}")


def page_problem():
    """The /healthz problem while browsers report this page's own script blocked under the policy served now."""
    if time.monotonic() - _page_seen["at"] > 15:
        try:
            _page_seen["value"] = PAGE_REPORTS.get("blocked")
        except Exception:   # noqa: BLE001 - the database's own state is reported separately
            pass
        _page_seen["at"] = time.monotonic()
    found = _page_seen["value"]
    if not isinstance(found, dict) or time.time() * 1000 - found.get("at", 0) > PAGE_REPORT_DAYS * 86_400_000:
        return None
    if found.get("policy") != hashlib.sha256(page_policy()[1].encode()).hexdigest():
        return None   # a later deploy changed the page or its policy
    return f"browsers block the page's script ({found.get('page') or '/'}), so it does not load"


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = os.name != "nt"   # on Windows take the port exclusively instead

    def server_bind(self):
        if os.name == "nt":
            self.socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        super().server_bind()

    def handle_error(self, request, client_address):
        if isinstance(sys.exc_info()[1], (ConnectionError, TimeoutError)):
            return
        ERRORS.report(sys.exc_info()[1])
        super().handle_error(request, client_address)

    # At most this many connections are served at once (one thread each); past that a new one gets a bare 503 and is
    # closed, instead of the process starting threads without end. The gateway is the only caller in the cluster.
    MAX_CONNECTIONS = 128

    def server_activate(self):
        self.slots = threading.BoundedSemaphore(self.MAX_CONNECTIONS)
        super().server_activate()

    def process_request(self, request, client_address):
        if not self.slots.acquire(blocking=False):
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\nContent-Length: 0\r\nRetry-After: 2\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self.slots.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self.slots.release()


# Headers that only a request through the tunnel carries (Cloudflare's, and the gateway's X-Forwarded-*).
LOCAL_NEVER = ("Cf-Connecting-IP", "Cf-Ray", "Cf-Visitor", "X-Forwarded-For", "X-Forwarded-Host", "X-Sphere-Auth")
# A program on this PC that changes something over loopback (POST) also sends this header with the token in
# <data>\local-token.txt (made once, readable only by this account), as music does with X-Music-Token.
LOCAL_TOKEN_HEADER = "X-West-Token"
# In the cluster the same token comes from the secret west-local-token (WESTVIEWER_LOCAL_TOKEN_FILE), for
# programs that reach the pod through `sk port-forward` (which arrives on the pod's loopback).
LOCAL_TOKEN_FILE = Path(os.environ.get("WESTVIEWER_LOCAL_TOKEN_FILE") or STATE / "local-token.txt")


def owner_only(path):
    """Only this account may read the file: no inherited access (other accounts on this PC, sandbox users).
    True when that took; False means the file must not hold a secret."""
    try:
        if os.name == "nt":
            if not os.environ.get("USERNAME"):
                return False
            done = subprocess.run(["icacls", str(path), "/inheritance:r", "/grant:r", f"{os.environ['USERNAME']}:F"],
                                  capture_output=True, check=False, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return done.returncode == 0
        os.chmod(path, 0o600)
        return True
    except OSError:
        return False


def local_token():
    """The X-West-Token value, made once in the data folder. None (changes over loopback refused) when a token file
    was named (WESTVIEWER_LOCAL_TOKEN_FILE: the pod's read-only secret) but holds no usable token, or when a new
    file could not be restricted to this account."""
    try:
        s = LOCAL_TOKEN_FILE.read_text("ascii").strip()
        if len(s) >= 32 and all(c in "0123456789abcdef" for c in s):
            return s
    except (OSError, ValueError):
        pass
    if os.environ.get("WESTVIEWER_LOCAL_TOKEN_FILE"):
        log(f"[local] {LOCAL_TOKEN_FILE} holds no usable token: changes made on this PC are refused")
        return None
    s = secrets.token_hex(32)
    try:
        LOCAL_TOKEN_FILE.write_bytes(b"")   # restrict it before the secret goes in
        if not owner_only(LOCAL_TOKEN_FILE):
            LOCAL_TOKEN_FILE.unlink(missing_ok=True)
            log(f"[local] could not restrict {LOCAL_TOKEN_FILE.name} to this account: changes made on this PC are refused")
            return None
        LOCAL_TOKEN_FILE.write_text(s, "ascii")
    except OSError as e:
        log(f"[local] cannot write {LOCAL_TOKEN_FILE.name} ({type(e).__name__}): changes made on this PC are refused")
        return None
    return s


LOCAL_TOKEN = local_token()


def digits(value, longest=9):
    return isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= longest


def num(value, low, high):
    if isinstance(value, bool) or not isinstance(value, (int, float)) or value != value or not low <= value <= high:
        raise Problem(400, "Bad request")
    return value


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "WestViewer"
    sys_version = ""
    timeout = 120

    def log_message(self, *_):
        pass

    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", extra=None, packed=None):
        """`packed`: the body already gzipped (a file's, made once); other text is gzipped here as it goes out."""
        if isinstance(body, str):
            body = body.encode()
        headers = {**HEADERS, "Content-Type": content_type, "Cache-Control": "no-store", **(extra or {})}
        if status == 200 and len(body) >= GZIP_MIN and gzip_ok(content_type):
            headers["Vary"] = "Accept-Encoding"
            if accepts_gzip(self.headers):
                body = packed if packed is not None else gzip.compress(body, 5, mtime=0)
                headers["Content-Encoding"] = "gzip"
        headers["Content-Length"] = str(len(body))
        self.send_response(status)
        if status == 304:
            del headers["Content-Type"], headers["Content-Length"]
        for key, value in headers.items():
            self.send_header(key, value)
        self.end_headers()
        if body and self.command != "HEAD":
            self.wfile.write(body)

    def json(self, status, data, extra=None):
        self.send(status, json.dumps(data, separators=(",", ":")), "application/json", extra)

    def file(self, path, content_type, cache_control="private, max-age=86400"):
        found = asset(path)
        if not found:
            return self.send(404, "Not found")
        body, etag, packed = found
        if packed is None or not gzip_ok(content_type):
            packed = None
        elif accepts_gzip(self.headers):
            etag = etag[:-1] + '-gz"'   # the gzipped copy is a different answer, so it gets its own strong ETag
        extra = {"Cache-Control": cache_control, "ETag": etag}
        if packed is not None:
            extra["Vary"] = "Accept-Encoding"
        if content_type.startswith("text/html"):
            extra["Content-Security-Policy"] = app_csp(body, found[1])
        if etag in self.headers.get("If-None-Match", ""):
            return self.send(304, b"", content_type, extra)
        return self.send(200, body, content_type, extra, packed)

    def local(self):
        """Made on this PC itself, not through the tunnel. The gateway connects from loopback too, so what tells
        them apart is the Host (the gateway always sends the public name) and the headers it and Cloudflare add."""
        try:
            loopback = ipaddress.ip_address(self.client_address[0]).is_loopback
        except ValueError:
            loopback = False
        host = self.headers.get("Host", "").lower()
        return (loopback and host in self.server.local_hosts
                and not any(self.headers.get(h) for h in LOCAL_NEVER) and self.not_another_site(host))

    def not_another_site(self, host):
        """Not a page on another site making the owner's browser ask (anime's rule): a browser names the page in
        Origin and says in Sec-Fetch-Site whether it is this site's own. A plain program sends neither."""
        origin = self.headers.get("Origin")
        if origin is not None and origin.lower() != f"http://{host}":
            return False
        site = self.headers.get("Sec-Fetch-Site")
        return site is None or site in ("same-origin", "none")

    def local_token_ok(self):
        got = self.headers.get(LOCAL_TOKEN_HEADER) or ""
        return LOCAL_TOKEN is not None and secrets.compare_digest(got.encode("ascii", "replace"), LOCAL_TOKEN.encode())

    def who(self):
        """The signed-in account; a request made on this PC itself (not through the tunnel) needs none."""
        if self.local():
            return {"login": "this PC", "local": True}
        # The assertion must be for this site's own public name, whatever Host the request claims.
        return sphere_user(self.headers.get("X-Sphere-Auth"), self.server.hostname)

    def bad_framing(self):
        """A body this server would not read (any on GET/HEAD, chunked anywhere, or two lengths) would otherwise
        be taken for the next request on the connection: refuse it and hang up."""
        lengths = self.headers.get_all("Content-Length") or []
        if self.headers.get("Transfer-Encoding") is not None or len(lengths) > 1:
            return True
        return self.command != "POST" and bool(lengths) and lengths[0].strip() != "0"

    def do_GET(self):
        self.body_read = False
        if self.bad_framing():
            self.close_connection = True
            return self.send(400, "Bad request", extra={"Connection": "close"})
        try:
            self.handle_route()
        except Problem as e:
            self.json(e.status, {"error": e.text})
        except (BrokenPipeError, ConnectionError):
            self.close_connection = True
        except Upstream as e:
            log(f"[upstream] {self.path.split('?')[0]}: {e}")
            try:
                self.json(502, {"error": "A source could not be reached. Try again in a moment."})
            except Exception:
                self.close_connection = True
        except Exception as e:
            path = self.path.split("?")[0]
            log(f"[error] {path}: {type(e).__name__}: {str(e)[:200]}")
            ERRORS.report(e, self.command, path if path in ERROR_ROUTES else "/other", self.headers.get("traceparent"))
            try:
                self.json(500, {"error": "Something went wrong. Try again."})
            except Exception:
                self.close_connection = True
        finally:
            if self.command == "POST" and not self.body_read:   # its body is still on the connection
                self.close_connection = True

    do_HEAD = do_GET
    do_POST = do_GET

    def body(self):
        given = (self.headers.get("Content-Length") or "0").strip()
        length = int(given) if digits(given, 5) else -1   # plain digits only: no sign, "_" or other int() leniency
        if not 0 <= length <= 4096:
            self.close_connection = True
            raise Problem(400, "Bad request")
        raw = self.rfile.read(length)
        self.body_read = len(raw) == length
        try:
            data = json.loads(raw or b"{}")
        except ValueError:
            raise Problem(400, "Bad request") from None
        return data if isinstance(data, dict) else {}

    def handle_route(self):
        host = self.headers.get("Host", "").lower()
        if host not in self.server.hosts:
            self.close_connection = True
            return self.json(403, {"error": "forbidden"})
        url = urlsplit(self.path)
        path, query, method = url.path, parse_qs(url.query), self.command
        one = lambda name: (query.get(name) or [""])[0].strip()  # noqa: E731
        if path == "/csp-report" and method == "POST":
            data = self.body() if self.who() else {}
            note_page_report(data)
            return self.send(204, b"")
        if method == "POST":
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != host:
                self.close_connection = True
                return self.json(403, {"error": "forbidden"})
        elif path == "/livez":   # the process answers (the cluster's liveness probe): never the database's state
            return self.json(200, health(True))
        elif path == "/healthz":
            ok = DB.health()
            if not ok:
                return self.json(503, health(False, error="database unavailable", build=build_info(ROOT)))
            problem = page_problem()   # still 200: the pods can serve, the page itself is broken
            return self.json(200, health(not problem, **({"problems": [problem]} if problem else {}),
                                         build=build_info(ROOT)))
        if path in OPEN and method != "POST":
            return self.file(*OPEN[path], *(("no-cache",) if path in REVALIDATE else ()))
        user = self.who()
        if path == "/login" and method != "POST" and user:   # where the gateway's sign-in comes back, as on manga and anime
            return self.send(303, extra={"Location": "/"})
        if not user:
            if method == "POST":
                self.body()
            if method != "POST" and "text/html" in self.headers.get("Accept", ""):
                return self.send(401, message_page("West", "Sign in with spherein.space to browse and watch.",
                                                   "/.sphere/login?" + urlencode({"next": path}), "Sign in"),
                                 "text/html; charset=utf-8")
            return self.json(401, {"error": "Sign in first"})
        if method == "POST":
            data = self.body()
            if user.get("local") and not self.local_token_ok():
                raise Problem(403, f"A change made on this PC needs the {LOCAL_TOKEN_HEADER} header (the token is in local-token.txt in the data folder).")
            if user.get("guest"):
                # The player reports progress as it plays: take it and keep nothing. Everything else is refused.
                if path == "/api/progress":
                    return self.json(200, {"guest": True})
                raise Problem(403, "Guests can browse and watch; lists and progress are the owner's.")
            kind, mid = data.get("type"), data.get("id")
            if kind not in TYPES or not isinstance(mid, str) or not IMDB.fullmatch(mid):
                raise Problem(400, "Unknown title")
            if path == "/api/list":
                return self.json(200, set_listed(kind, mid, bool(data.get("on"))))
            if path == "/api/hide":
                return self.json(200, hide(mid))
            s = int(num(data.get("s", 0), 0, 999)) if kind == "series" else 0
            e = int(num(data.get("e", 0), 0, 9999)) if kind == "series" else 0
            if path in ("/api/progress", "/api/server"):
                sid, n = data.get("sid", ""), int(num(data.get("n", 0), 0, 1e9))
                if not isinstance(sid, str) or not re.fullmatch(r"[\w-]{0,40}", sid):
                    raise Problem(400, "Bad request")
            if path == "/api/server":
                return self.json(200, set_server(kind, mid, data.get("server"), data.get("well") is True,
                                                 num(data.get("age", 0), -1e12, 1e12), sid, n))
            if path == "/api/progress":
                t, d = num(data.get("t", 0), 0, 86400), num(data.get("d", 0), 0, 86400)
                # A page from before December 2026 (no sid) posts the address's start time, without a length, on opening.
                opened = data.get("open") is True or (not sid and not d)
                return self.json(200, record(kind, mid, s, e, t, d, bool(data.get("ended")), opened,
                                             num(data.get("age", 0), -1e12, 1e12), sid, n))
            if path == "/api/seen":
                return self.json(200, set_seen(kind, mid, s, e, bool(data.get("on")), bool(data.get("upto")),
                                               num(data.get("age", 0), -1e12, 1e12)))
            return self.json(404, {"error": "Not found"})

        if APP_PATHS.match(path):
            return self.file(WEB / "index.html", "text/html; charset=utf-8", "private, no-cache")
        if path == "/api/me":
            # The Fire TV app says in its user agent whether its player remote controls work there (WestTV/2):
            # note each app build the first time it connects, so the log shows what a TV can do.
            tv = re.search(r"SphereTV/\S{1,30}(?: WestTV/\S{1,30})?", self.headers.get("User-Agent", "")[:500])
            if tv and tv.group(0) not in TV_SEEN and len(TV_SEEN) < 20:
                name = CONTROL.sub("", tv.group(0))[:80]
                TV_SEEN.add(tv.group(0))
                log(f"[tv] app connected: {name}" + ("" if "WestTV/" in name else " (no player remote controls)"))
            return self.json(200, {"local": bool(user.get("local")), "guest": bool(user.get("guest"))})
        if user.get("guest") and path in GUEST_EMPTY:
            return self.json(200, GUEST_EMPTY[path])
        if path == "/api/tvstat":
            # The Fire TV app's watchdog on a live feed (sportsWatch in index.html): seconds played and stalled since
            # its last note, the lowest buffer, the picture size, frames dropped, and what it did about it.
            now = time.time()
            TV_STAT[:] = [t for t in TV_STAT if now - t < 600]
            if len(TV_STAT) < 40:
                TV_STAT.append(now)
                keys = ("ev", "q", "played", "stalled", "stalls", "low", "size", "drop", "act")
                log("[tv] play " + " ".join(f"{k}={v}" for k in keys if (v := re.sub(r"[^\w./-]", "", one(k))[:16])))
            return self.json(200, {})
        if path == "/api/catalog":
            kind, which, genre = one("type"), one("list") or "popular", one("genre")
            if kind not in TYPES or which not in LISTS:
                raise Problem(400, "Unknown list")
            if which == "new":
                genre = genre if re.fullmatch(r"(19|20)\d\d", genre) else ""
            elif genre and genre not in (SERIES_GENRES if kind == "series" else GENRES):
                raise Problem(400, "Unknown genre")
            skip = int(one("skip")) if digits(one("skip"), 4) else 0
            return self.json(200, {"items": catalog(kind, which, genre, min(skip, 2000))})
        if path == "/api/genres":
            return self.json(200, {"movie": GENRES, "series": SERIES_GENRES})
        if path == "/api/search":
            q = one("q")[:100]
            if len(q) < 2 or CONTROL.search(q):
                return self.json(200, {"movies": [], "series": []})
            return self.json(200, search(q))
        if path == "/api/about":
            q = one("q")[:200]
            return self.json(200, {"items": [] if CONTROL.search(q) else about(q)})
        if path == "/api/like":
            kind, mid = one("type"), one("id")
            if kind not in TYPES or not IMDB.fullmatch(mid):
                raise Problem(400, "Unknown title")
            return self.json(200, like(kind, mid))
        if path == "/api/meta":
            kind, mid = one("type"), one("id")
            if kind not in TYPES or not IMDB.fullmatch(mid):
                raise Problem(400, "Unknown title")
            m = meta(kind, mid, one("refresh") == "1")
            return self.json(200, {**m, "state": GUEST_STATE if user.get("guest") else state_of(kind, mid, m)})
        if path == "/api/airing":
            return self.json(200, {"items": airing()})
        if path == "/api/sports":
            return self.json(200, {"events": sports(one("scores") != "0"), "at": int(time.time())})
        if path == "/api/providers":
            return self.json(200, {"providers": providers()})
        if path == "/api/continue":
            return self.json(200, {"items": continue_watching()})
        if path == "/api/calendar":
            return self.json(200, {"items": calendar()})
        if path == "/api/library":
            return self.json(200, library())
        return self.json(404, {"error": "Not found"})


def watch_for_stalls():
    """Writes every thread's stack to the log while the whole process is frozen (10 s; often from 5 s)."""
    import faulthandler
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return
    while True:
        # re-armed every 5 s (it was every 1 s); the 10 s timeout stays above that, so a
        # normal loop never fires it and any freeze of 10 s or more (often from 5 s) is dumped
        faulthandler.dump_traceback_later(10, file=sys.stderr)
        time.sleep(5)


def main():
    parser = argparse.ArgumentParser(description="A movie and TV show aggregator for a phone or TV browser.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WESTVIEWER_PORT") or 8870))
    parser.add_argument("--hostname", default=os.environ.get("WESTVIEWER_HOSTNAME") or "west.spherein.space",
                        help="the public name the Cloudflare Tunnel serves this under")
    parser.add_argument("--no-checks", action="store_true", help="do not probe the players (for test copies)")
    parser.add_argument("--bind", default=os.environ.get("WESTVIEWER_BIND") or "127.0.0.1",
                        help="address to listen on (0.0.0.0 in the cluster)")
    parser.add_argument("--import-legacy", metavar="DIR",
                        help="import list.json and progress.json from DIR into PostgreSQL (idempotent), then exit")
    args = parser.parse_args()
    if args.import_legacy:
        print(json.dumps(sphere_pg.import_legacy(DB, {"list.json": my_list, "progress.json": progress}, args.import_legacy, log)))
        return
    server = Server((args.bind, args.port), Handler)
    server.hostname = args.hostname.strip().lower().strip(".")
    server.local_hosts = {f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    server.hosts = {server.hostname} | server.local_hosts
    ERRORS.install().start()
    threading.Thread(target=watch_for_stalls, name="stall-watch", daemon=True).start()
    if not args.no_checks:
        threading.Thread(target=check_providers, name="player-check", daemon=True).start()
    log(f"WestViewer on http://{args.bind}:{args.port} for https://{server.hostname}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
