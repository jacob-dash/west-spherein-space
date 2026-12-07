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

Your list, what you have watched and where you stopped are kept here, in the data
folder (list.json, progress.json), so the phone and the TV share them.

It listens on loopback only. The Cloudflare Tunnel sends west.spherein.space through
the sphere-auth gateway, whose X-Sphere-Auth header says who is signed in. Requests
made on this PC itself, not through the tunnel, need no sign-in.

Python 3.10+, standard library only:  python server.py [--port 8870]
"""
import argparse
import hashlib
import base64
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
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


# No console (pythonw, or started detached with output thrown away): keep a log, moved aside past 2 MB.
if not (_console(sys.stdout) and _console(sys.stderr)):
    _log = STATE / "server.log"
    try:
        if _log.stat().st_size > 2_000_000:
            _log.replace(_log.with_suffix(".log.1"))
    except OSError:
        pass
    sys.stdout = sys.stderr = open(_log, "a", buffering=1, encoding="utf-8")

sys.path.insert(0, str(ROOT))
from sphere_auth import identity as sphere_identity  # noqa: E402

WEB = ROOT / "web"
OPEN = {   # served without a session
    "/manifest.json": (WEB / "manifest.json", "application/manifest+json"),
    "/icon.svg": (WEB / "icon.svg", "image/svg+xml"),
    "/tv.js": (WEB / "tv.js", "text/javascript"),
    "/tv.apk": (ROOT / "firetv" / "WestTV.apk", "application/vnd.android.package-archive"),   # the Fire TV app (no secrets in it)
}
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
APP_CSP = ("default-src 'self'; script-src 'self' {hashes}; style-src 'self' 'unsafe-inline'; img-src 'self' https: data:; "
           "connect-src 'self'; frame-src https:; object-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'self'")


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


def fetch(url, timeout=20, headers=None):
    """(status, body bytes). Network failures raise Upstream."""
    req = urllib.request.Request(url, headers={"User-Agent": API_UA, "Accept": "application/json", **(headers or {})})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, r.read()
    except urllib.error.HTTPError as e:
        try:
            return e.code, e.read()
        finally:
            e.close()
    except (urllib.error.URLError, OSError, ValueError) as e:
        raise Upstream(f"{urlsplit(url).netloc}: {type(e).__name__}") from None


def fetch_json(url, **kw):
    status, body = fetch(url, **kw)
    if status >= 400:
        raise Upstream(f"{urlsplit(url).netloc} answered {status}")
    try:
        return json.loads(body)
    except ValueError:
        raise Upstream(f"{urlsplit(url).netloc} sent no JSON") from None


class TTLCache:
    """key -> value for a while. Requests for the same missing key at the same time wait for one answer.
    A value that cannot be fetched again is served stale for up to a day rather than failing."""

    def __init__(self, size=2000):
        self.size, self.data, self.lock, self.pending = size, {}, threading.Lock(), {}

    def get(self, key, seconds, make, force=False):
        if not force and (hit := self.fresh(key, seconds)):
            return hit[1]
        with self.lock:
            gate = self.pending.setdefault(key, threading.Lock())
        try:
            with gate:
                if not force and (hit := self.fresh(key, seconds)):
                    return hit[1]
                try:
                    value = make()
                except Upstream:
                    if (old := self.fresh(key, 86400)) is not None:
                        return old[1]
                    raise
                self.put(key, value)
                return value
        finally:
            with self.lock:
                if self.pending.get(key) is gate:
                    del self.pending[key]

    def fresh(self, key, seconds):
        hit = self.data.get(key)
        return hit if hit and time.time() - hit[0] < seconds else None

    def put(self, key, value):
        with self.lock:
            if len(self.data) >= self.size:   # the older half goes
                for k in sorted(self.data, key=lambda k: self.data[k][0])[: self.size // 2]:
                    del self.data[k]
            self.data[key] = (time.time(), value)


cache = TTLCache()
pool = ThreadPoolExecutor(max_workers=8, thread_name_prefix="meta")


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


class Store:
    """A dict kept in a JSON file in the data folder, written whole (to a temp file, then swapped in)."""

    def __init__(self, name):
        self.file, self.lock = STATE / name, threading.Lock()
        try:
            self.data = json.loads(self.file.read_text("utf-8"))
            if not isinstance(self.data, dict):
                self.data = {}
        except (OSError, ValueError):
            self.data = {}

    def snapshot(self):
        with self.lock:
            return json.loads(json.dumps(self.data))

    def change(self, fn):
        with self.lock:
            result = fn(self.data)
            tmp = self.file.with_suffix(".tmp")
            try:
                tmp.write_text(json.dumps(self.data, separators=(",", ":")), "utf-8")
                tmp.replace(self.file)
            except OSError as e:
                log(f"[files] cannot save {self.file.name}: {type(e).__name__}")
            return result


# ------------------------------------------------------------- sign-in ----
# The sphere-auth gateway in front of this site signs people in; its X-Sphere-Auth
# header is checked here too (the shared key), and only the owner's GitHub ids pass.

NEWSMAP_ENV = Path(os.environ.get("NEWSMAP_DIR") or Path.home() / "Desktop" / "NewsMap") / ".env"
SPHERE_CONFIG = Path(os.environ.get("SPHERE_AUTH_DIR") or Path.home() / ".t3" / "projects" / "auth-spherein-space") / "sphere.config.json"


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
    ids = {str(i) for i in (sphere_config.get() or {}).get("allowedGithubIds", [])}
    ids |= set(newsmap_env.get().get("ADMIN_GITHUB_IDS", "").replace(" ", "").split(","))
    return {i for i in ids if i.isdigit()}


def sphere_user(token, host):
    if not token:
        return None
    p = sphere_identity(token, host)
    if not p or str(p.get("sub")) not in allowed_ids():
        return None
    amr = p.get("amr") if isinstance(p.get("amr"), list) else []
    # A guest link may browse and watch, never see or change the owner's list and history.
    return {"id": str(p["sub"]), "login": str(p.get("login") or ""), "guest": "guest" in amr}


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
    if m.get("background"):
        out["bg"] = m["background"]
    if m.get("logo"):
        out["logo"] = m["logo"]
    if m.get("description"):
        out["text"] = str(m["description"])[:400]
    if m.get("genres") or m.get("genre"):
        out["genres"] = list(m.get("genres") or m.get("genre"))[:4]
    return out if out["name"] else None


def cards(metas, kind):
    seen, out = set(), []
    for m in metas or []:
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
            items.sort(key=lambda c: -float(c.get("rating") or 0))
        return items
    return cache.get(key, 6 * 3600, run)


def search(q):
    def run():
        out = []
        futures = {k: pool.submit(fetch_json, f"{CINEMETA}/catalog/{k}/top/search={quote(q)}.json") for k in TYPES}
        for k, f in futures.items():
            try:
                out.append(cards(f.result().get("metas"), k))
            except Upstream as e:
                log(f"[search] {k}: {e}")
                out.append([])
        if not any(out):
            raise Upstream("search failed")
        return {"movies": out[0], "series": out[1]}
    return cache.get(("search", q.lower()), 3600, run)


def iso_ts(text):
    try:
        return datetime.fromisoformat(str(text).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


def meta(kind, mid, force=False):
    """Everything about one title, episodes grouped by season."""
    def run():
        m = fetch_json(f"{CINEMETA}/meta/{kind}/{mid}.json", timeout=25).get("meta")
        if not isinstance(m, dict) or not m.get("name"):
            raise Problem(404, "Not found")
        out = card({**m, "id": mid}, kind) or {"id": mid, "type": kind, "name": mid}
        out.update({
            "text": str(m.get("description") or ""),
            "released": m.get("released"),
            "runtime": str(m.get("runtime") or ""),
            "cast": list(m.get("cast") or [])[:12],
            "director": list(m.get("director") or [])[:4],
            "writer": list(m.get("writer") or [])[:4],
            "country": str(m.get("country") or ""),
            "awards": str(m.get("awards") or ""),
            "status": str(m.get("status") or ""),
            "tmdb": m.get("moviedb_id") if isinstance(m.get("moviedb_id"), int) else None,
            "trailers": [t["source"] for t in m.get("trailers") or [] if isinstance(t, dict) and re.fullmatch(r"[\w-]{6,20}", str(t.get("source")))][:3],
            "poster": poster_of({**m, "id": mid}, "large"),
            "bg": m.get("background") or "",
            "logo": m.get("logo") or "",
        })
        if kind == "series":
            eps = []
            for v in m.get("videos") or []:
                s, e = v.get("season"), v.get("episode", v.get("number"))
                if not isinstance(s, int) or not isinstance(e, int):
                    continue
                eps.append({"s": s, "e": e, "name": str(v.get("name") or v.get("title") or f"Episode {e}")[:200],
                            "at": iso_ts(v.get("released") or v.get("firstAired")) if (v.get("released") or v.get("firstAired")) else None,
                            "thumb": v.get("thumbnail") or "", "text": str(v.get("overview") or v.get("description") or "")[:600],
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
        today = datetime.now(timezone(timedelta(hours=-5))).date()
        jobs = [pool.submit(fetch_json, f"https://api.tvmaze.com/schedule?country=US&date={d}") for d in (today, today - timedelta(days=1))]
        jobs += [pool.submit(fetch_json, f"https://api.tvmaze.com/schedule/web?date={d}") for d in (today, today - timedelta(days=1))]
        best = {}
        for job in jobs:
            try:
                rows = job.result()
            except Upstream as e:
                log(f"[tvmaze] {e}")
                continue
            for ep in rows if isinstance(rows, list) else []:
                show = ep.get("show") or (ep.get("_embedded") or {}).get("show") or {}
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
EASTERN = timezone(timedelta(hours=-5))


def https_url(value):
    value = str(value or "")
    return value if value.startswith("https://") and not CONTROL.search(value) and len(value) < 600 else ""


def ppv_events():
    def run():
        data = fetch_json(PPV, headers={"User-Agent": BROWSER_UA}, timeout=20)
        now, out = time.time(), []
        for cat in data.get("streams") or []:
            cname = str(cat.get("category") or "Other")[:40]
            for s in cat.get("streams") or []:
                iframe = https_url(s.get("iframe"))
                if not iframe or not isinstance(s.get("id"), int):
                    continue
                always = bool(s.get("always_live") or cat.get("always_live"))
                starts, ends = s.get("starts_at") or 0, s.get("ends_at") or 0
                if not always and ends and ends < now - 1800:
                    continue
                feeds = [{"name": str(s.get("source_tag") or "Main")[:60], "iframe": iframe}]
                for sub in s.get("substreams") or []:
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
        for ev in data.get("events") or []:
            comp = (ev.get("competitions") or [{}])[0]
            st = (comp.get("status") or ev.get("status") or {}).get("type") or {}
            teams = []
            for c in comp.get("competitors") or []:
                t = c.get("team") or {}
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
    path = ESPN_LEAGUES.get(ev["league"])
    if not path or ev["always"] or not ev["starts"]:
        return None
    sides = re.split(r"\s+(?:vs\.?|v\.?|at|@)\s+", ev["name"], maxsplit=1, flags=re.I)
    if len(sides) != 2:
        return None
    day = datetime.fromtimestamp(ev["starts"], EASTERN).strftime("%Y%m%d")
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
        for e, sc in zip(wanted, pool.map(score_for, wanted)):
            if sc:
                e["score"] = sc
    out.sort(key=lambda e: (not e["live"], e["always"], e["starts"] or 0, -e["viewers"]))
    return out


# ------------------------------------------------------------- players ----
# Placeholders: {imdb} {tmdb} {s} {e} {t} (seconds to start at) {color} (accent, hex without #).
# "events": the player posts its position to the page (VidLink / VidFast / Videasy style).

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
    rows = data.get("providers") if isinstance(data, dict) else data
    out = []
    for p in rows if isinstance(rows, list) else []:
        if not isinstance(p, dict) or not re.fullmatch(r"[\w-]{1,30}", str(p.get("id"))):
            continue
        if not all(str(p.get(k, "")).startswith("https://") for k in ("movie", "tv")):
            continue
        out.append({"id": p["id"], "name": str(p.get("name") or p["id"])[:40], "needs": "tmdb" if p.get("needs") == "tmdb" else "imdb",
                    "events": bool(p.get("events")), "movie": p["movie"], "tv": p["tv"], "off": bool(p.get("off"))})
    if not out:
        raise ValueError("no usable providers")
    return out


provider_file = WatchedFile(STATE / "providers.json", parse_providers, None)
provider_health = {}   # id -> {"ok": bool, "at": ts, "ms": int}


def providers():
    rows = provider_file.get() or DEFAULT_PROVIDERS
    return [{**p, "health": provider_health.get(p["id"])} for p in rows if not p.get("off")]


def check_providers():
    """Every few hours: does each player answer for a well-known film from this PC? A hint for ordering, nothing more
    (the viewer's own network loads the player, and some names do not resolve here but do elsewhere)."""
    while True:
        for p in providers():
            url = p["movie"].format(imdb="tt1375666", tmdb=27205, s=1, e=1, t=0, color="d97757")
            started = time.monotonic()
            try:
                status, body = fetch(url, timeout=12, headers={"User-Agent": BROWSER_UA, "Accept": "text/html"})
                ok = status < 400 and len(body) > 600 and b"Redirecting..." not in body[:2000]
            except Upstream:
                ok = False
            provider_health[p["id"]] = {"ok": ok, "at": int(time.time()), "ms": int((time.monotonic() - started) * 1000)}
        log("[players] " + " ".join(f"{k}:{'ok' if v['ok'] else 'down'}" for k, v in provider_health.items()))
        time.sleep(3 * 3600)


# ------------------------------------------------- list and progress ----

my_list = Store("list.json")        # id -> {type, name, poster, year, at}
progress = Store("progress.json")   # id -> {type, name, poster, bg, s, e, t, d, at, seen: {"s:e"|"movie": ts}, hidden}
DONE_AT = 0.9


def summary_of(m):
    return {"type": m["type"], "name": m["name"], "poster": m.get("poster") or "", "bg": m.get("bg") or "", "year": m.get("year") or ""}


def set_listed(kind, mid, on):
    m = meta(kind, mid)
    def go(d):
        if on:
            d[mid] = {**summary_of(m), "at": int(time.time())}
        else:
            d.pop(mid, None)
    my_list.change(go)
    return {"ok": True, "listed": on}


def record(kind, mid, s, e, t, d, ended):
    """Where playback is; past 90% (or the end) it counts as watched."""
    m = meta(kind, mid)
    key = "movie" if kind == "movie" else f"{s}:{e}"
    done = bool(ended) or bool(d and t / d >= DONE_AT)
    def go(data):
        entry = data.get(mid) or {"seen": {}}
        entry.update(summary_of(m))
        length = d
        if not length and (entry.get("s"), entry.get("e")) == (s, e):   # opened again: keep the length it knew
            length = entry.get("d", 0)
        entry.update({"s": s, "e": e, "t": round(t, 1), "d": round(length, 1), "at": int(time.time()), "hidden": False})
        if done:
            entry.setdefault("seen", {})[key] = int(time.time())
            entry["t"] = 0
        data[mid] = entry
        return entry
    entry = progress.change(go)
    return {"ok": True, "done": done, "seen": list(entry.get("seen", {}))}


def set_seen(kind, mid, s, e, on, upto=False):
    """Mark one episode (or the movie) watched or not; `upto` also marks every aired episode before it."""
    m = meta(kind, mid)
    keys = ["movie"] if kind == "movie" else [f"{s}:{e}"]
    if kind == "series" and upto:
        keys = [f"{x['s']}:{x['e']}" for x in m.get("episodes", []) if x["s"] > 0 and (x["s"], x["e"]) <= (s, e) and aired(x)] or keys
    def go(data):
        entry = data.get(mid) or {"seen": {}, "t": 0, "d": 0}
        entry.update(summary_of(m))
        seen = entry.setdefault("seen", {})
        for k in keys:
            if on:
                seen[k] = int(time.time())
            else:
                seen.pop(k, None)
        if on and kind == "series":
            entry.update({"s": s, "e": e, "t": 0, "d": 0})
        entry["at"], entry["hidden"] = int(time.time()), False
        data[mid] = entry
        return entry
    entry = progress.change(go)
    return {"ok": True, "seen": list(entry.get("seen", {}))}


def hide(mid):
    def go(data):
        if mid in data:
            data[mid]["hidden"] = True
    progress.change(go)
    return {"ok": True}


def next_up(entry, eps, now):
    """(episode to play, how many aired unseen after the last watched one) for a series, or (None, 0)."""
    seen = entry.get("seen") or {}
    regular = [x for x in eps if x["s"] > 0]
    last = max(((x["s"], x["e"]) for x in regular if f"{x['s']}:{x['e']}" in seen), default=None)
    cur = (entry.get("s"), entry.get("e"))
    if cur[0] and f"{cur[0]}:{cur[1]}" not in seen:   # opened, not finished: that one again
        here = next((x for x in regular if (x["s"], x["e"]) == cur), None)
        if here:
            return here, 0   # the count is of new episodes only
    after = [x for x in regular if (last is None or (x["s"], x["e"]) > last) and f"{x['s']}:{x['e']}" not in seen]
    ready = [x for x in after if aired(x, now)]
    fresh = sum(1 for x in ready if now - x["at"] < 8 * 86400)
    return (ready[0], fresh) if ready else (None, 0)


def continue_watching():
    now, out = time.time(), []
    data = progress.snapshot()
    entries = sorted(((k, v) for k, v in data.items() if not v.get("hidden")), key=lambda kv: -kv[1].get("at", 0))[:40]
    series = {k: pool.submit(meta, "series", k) for k, v in entries if v.get("type") == "series"}
    for mid, v in entries:
        base = {"id": mid, "type": v["type"], "name": v.get("name", ""), "poster": v.get("poster", ""), "bg": v.get("bg", ""), "at": v.get("at", 0)}
        if v["type"] == "movie":
            if "movie" in (v.get("seen") or {}):
                continue
            out.append({**base, "t": v.get("t", 0), "d": v.get("d", 0)})
            continue
        try:
            m = series[mid].result()
        except (Upstream, Problem):
            continue
        ep, new = next_up(v, m.get("episodes", []), now)
        if not ep:
            continue
        resume = (ep["s"], ep["e"]) == (v.get("s"), v.get("e")) and v.get("t", 0) > 30
        out.append({**base, "s": ep["s"], "e": ep["e"], "ep": ep["name"], "thumb": ep.get("thumb", ""),
                    "t": v.get("t", 0) if resume else 0, "d": v.get("d", 0) if resume else 0, "new": new,
                    "fresh": bool(ep.get("at") and now - ep["at"] < 8 * 86400)})
    return out


def calendar():
    """Episodes of the shows on your list or in your history, from two weeks back to six weeks ahead."""
    now = time.time()
    data, listed = progress.snapshot(), my_list.snapshot()
    ids = {k for k, v in listed.items() if v.get("type") == "series"}
    ids |= {k for k, v in data.items() if v.get("type") == "series" and not v.get("hidden")}
    jobs = {k: pool.submit(meta, "series", k) for k in list(ids)[:80]}
    out = []
    for mid, job in jobs.items():
        try:
            m = job.result()
        except (Upstream, Problem):
            continue
        seen = (data.get(mid) or {}).get("seen") or {}
        for x in m.get("episodes", []):
            if x["s"] > 0 and x.get("at") and now - 14 * 86400 <= x["at"] <= now + 42 * 86400:
                out.append({"id": mid, "name": m["name"], "poster": m.get("poster", ""), "s": x["s"], "e": x["e"], "ep": x["name"],
                            "at": x["at"], "thumb": x.get("thumb", ""), "seen": f"{x['s']}:{x['e']}" in seen})
    out.sort(key=lambda x: x["at"])
    return out


def library():
    data, listed = progress.snapshot(), my_list.snapshot()
    items = [{"id": k, **v, "listed": True} for k, v in listed.items()]
    history = []
    for k, v in data.items():
        history.append({"id": k, "type": v["type"], "name": v.get("name", ""), "poster": v.get("poster", ""), "year": v.get("year", ""),
                        "at": v.get("at", 0), "watched": len(v.get("seen") or {}), "done": "movie" in (v.get("seen") or {}), "listed": k in listed})
    items.sort(key=lambda x: -x.get("at", 0))
    history.sort(key=lambda x: -x.get("at", 0))
    return {"list": items, "history": history}


def state_of(mid):
    p, listed = (progress.snapshot().get(mid) or {}), mid in my_list.data
    return {"listed": listed, "seen": list((p.get("seen") or {}).keys()), "s": p.get("s"), "e": p.get("e"),
            "t": p.get("t", 0), "d": p.get("d", 0)}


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

_assets, _assets_lock = {}, threading.Lock()


def asset(path):
    found = _assets.get(path)
    if found is None:
        def parse(raw):
            return raw, '"' + hashlib.blake2b(raw, digest_size=12).hexdigest() + '"'
        with _assets_lock:
            found = _assets.setdefault(path, WatchedFile(path, parse))
    return found.get()


TV_SEEN = set()
_csp_memo = {}
INLINE_SCRIPT = re.compile(rb"<script(?![^>]*\bsrc=)[^>]*>(.*?)</script>", re.S | re.I)


def app_csp(raw, etag):
    if etag not in _csp_memo:
        hashes = " ".join(f"'sha256-{base64.b64encode(hashlib.sha256(s).digest()).decode()}'" for s in INLINE_SCRIPT.findall(raw))
        _csp_memo.clear()
        _csp_memo[etag] = APP_CSP.format(hashes=hashes)
    return _csp_memo[etag]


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
        super().handle_error(request, client_address)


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

    def send(self, status, body=b"", content_type="text/plain; charset=utf-8", extra=None):
        if isinstance(body, str):
            body = body.encode()
        self.send_response(status)
        headers = {**HEADERS, "Content-Type": content_type, "Content-Length": str(len(body)), "Cache-Control": "no-store", **(extra or {})}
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
        body, etag = found
        extra = {"Cache-Control": cache_control, "ETag": etag}
        if content_type.startswith("text/html"):
            extra["Content-Security-Policy"] = app_csp(body, etag)
        if etag in self.headers.get("If-None-Match", ""):
            return self.send(304, b"", content_type, extra)
        return self.send(200, body, content_type, extra)

    def who(self):
        """The signed-in account; a request made on this PC itself (not through the tunnel) needs none."""
        public = self.headers.get("Host", "").lower() == self.server.hostname
        if not public and not self.headers.get("Cf-Connecting-IP") and not self.headers.get("Cf-Ray"):
            return {"login": "this PC", "local": True, "guest": False}
        return sphere_user(self.headers.get("X-Sphere-Auth"), self.headers.get("Host"))

    def do_GET(self):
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
            log(f"[error] {self.path.split('?')[0]}: {type(e).__name__}: {str(e)[:200]}")
            try:
                self.json(500, {"error": "Something went wrong. Try again."})
            except Exception:
                self.close_connection = True

    do_HEAD = do_GET
    do_POST = do_GET

    def body(self):
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1
        if not 0 <= length <= 4096:
            self.close_connection = True
            raise Problem(400, "Bad request")
        try:
            data = json.loads(self.rfile.read(length) or b"{}")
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
        if method == "POST":
            origin = self.headers.get("Origin")
            if origin is not None and urlsplit(origin).netloc.lower() != host:
                self.close_connection = True
                return self.json(403, {"error": "forbidden"})
        elif path == "/healthz":
            return self.send(200, "ok")
        if path in OPEN and method != "POST":
            return self.file(*OPEN[path], *(("no-cache",) if path == "/tv.js" else ()))
        user = self.who()
        if not user:
            if method == "POST":
                self.body()
            if method != "POST" and "text/html" in self.headers.get("Accept", ""):
                return self.send(401, message_page("West", "Sign in with spherein.space to browse and watch.",
                                                   "/.sphere/login?" + urlencode({"next": path}), "Sign in"),
                                 "text/html; charset=utf-8")
            return self.json(401, {"error": "Sign in first"})
        guest = bool(user.get("guest"))

        if method == "POST":
            data = self.body()
            if guest:
                raise Problem(403, "A guest link cannot change the list or history.")
            kind, mid = data.get("type"), data.get("id")
            if kind not in TYPES or not isinstance(mid, str) or not IMDB.fullmatch(mid):
                raise Problem(400, "Unknown title")
            if path == "/api/list":
                return self.json(200, set_listed(kind, mid, bool(data.get("on"))))
            if path == "/api/hide":
                return self.json(200, hide(mid))
            s = int(num(data.get("s", 0), 0, 999)) if kind == "series" else 0
            e = int(num(data.get("e", 0), 0, 9999)) if kind == "series" else 0
            if path == "/api/progress":
                t, d = num(data.get("t", 0), 0, 86400), num(data.get("d", 0), 0, 86400)
                return self.json(200, record(kind, mid, s, e, t, d, bool(data.get("ended"))))
            if path == "/api/seen":
                return self.json(200, set_seen(kind, mid, s, e, bool(data.get("on")), bool(data.get("upto"))))
            return self.json(404, {"error": "Not found"})

        if APP_PATHS.match(path):
            return self.file(WEB / "index.html", "text/html; charset=utf-8", "private, no-cache")
        if path == "/api/me":
            # The Fire TV app says in its user agent whether its player remote controls work there (WestTV/2):
            # note each app build the first time it connects, so the log shows what a TV can do.
            tv = re.search(r"SphereTV/\S+(?: WestTV/\S+)?", self.headers.get("User-Agent", ""))
            if tv and tv.group(0) not in TV_SEEN:
                TV_SEEN.add(tv.group(0))
                log(f"[tv] app connected: {tv.group(0)}" + ("" if "WestTV/" in tv.group(0) else " (no player remote controls)"))
            return self.json(200, {"local": bool(user.get("local")), "guest": guest})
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
        if path == "/api/meta":
            kind, mid = one("type"), one("id")
            if kind not in TYPES or not IMDB.fullmatch(mid):
                raise Problem(400, "Unknown title")
            m = meta(kind, mid, one("refresh") == "1")
            return self.json(200, {**m, "state": None if guest else state_of(mid)})
        if path == "/api/airing":
            return self.json(200, {"items": airing()})
        if path == "/api/sports":
            return self.json(200, {"events": sports(one("scores") != "0"), "at": int(time.time())})
        if path == "/api/providers":
            return self.json(200, {"providers": providers()})
        if path == "/api/continue":
            return self.json(200, {"items": [] if guest else continue_watching()})
        if path == "/api/calendar":
            return self.json(200, {"items": [] if guest else calendar()})
        if path == "/api/library":
            return self.json(200, {"list": [], "history": []} if guest else library())
        return self.json(404, {"error": "Not found"})


def watch_for_stalls():
    """Writes every thread's stack to the log while the whole process is frozen for 5 s."""
    import faulthandler
    try:
        sys.stderr.fileno()
    except (AttributeError, OSError, ValueError):
        return
    while True:
        faulthandler.dump_traceback_later(5, file=sys.stderr)
        time.sleep(1)


def main():
    parser = argparse.ArgumentParser(description="A movie and TV show aggregator for a phone or TV browser.")
    parser.add_argument("--port", type=int, default=int(os.environ.get("WESTVIEWER_PORT") or 8870))
    parser.add_argument("--hostname", default=os.environ.get("WESTVIEWER_HOSTNAME") or "west.spherein.space",
                        help="the public name the Cloudflare Tunnel serves this under")
    parser.add_argument("--no-checks", action="store_true", help="do not probe the players (for test copies)")
    args = parser.parse_args()
    server = Server(("127.0.0.1", args.port), Handler)
    server.hostname = args.hostname.strip().lower().strip(".")
    server.hosts = {server.hostname, f"127.0.0.1:{args.port}", f"localhost:{args.port}"}
    threading.Thread(target=watch_for_stalls, name="stall-watch", daemon=True).start()
    if not args.no_checks:
        threading.Thread(target=check_providers, name="player-check", daemon=True).start()
    log(f"WestViewer on http://127.0.0.1:{args.port} for https://{server.hostname}")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()


if __name__ == "__main__":
    main()
