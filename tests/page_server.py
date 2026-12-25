"""West for the browser tests (page.test.mjs): the real server.py on a free port with stand-in sources, JSON files in
an empty folder and a signed-in owner. Prints the port. POST /test/reset empties it; GET /test/watch is what is kept.
It binds to loopback only and never sees a database or the network."""
import json
import os
import sys
import tempfile
import time
from pathlib import Path

os.environ.update(SPHERE_PG="off", WESTVIEWER_DATA=tempfile.mkdtemp(prefix="west-page-"), SPHERE_LOG_STDOUT="1")
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402
from test_server import FILM, fake_json  # noqa: E402

server.log = lambda *parts: None


def sources(url, **kw):
    if "/catalog/movie/" in url and "/search=" not in url:
        return {"metas": [{"id": FILM, "name": "A Film", "background": "https://images.test/bg.jpg"}]}
    return fake_json(url, **kw)


server.fetch_json = sources
PLAYERS = [{"id": "fake", "name": "Fake", "needs": "imdb", "events": True, "movie": "https://player.test/movie/{imdb}?startAt={t}",
            "tv": "https://player.test/tv/{imdb}/{s}/{e}?startAt={t}"},
           {"id": "silent", "name": "Silent", "needs": "imdb", "movie": "https://player.test/silent/{imdb}", "tv": "https://player.test/silent/{imdb}/{s}/{e}"}]
server.sports = lambda *_: [{"id": 7, "name": "A Game", "icon": "", "sport": "Sport", "league": "League", "live": True, "always": False, "starts": 1, "ends": 0,
                             "score": None, "viewers": 1, "feeds": [{"name": "HD | One", "iframe": "https://player.test/live/one"}, {"name": "HD | Two", "iframe": "https://player.test/live/two"}]}]
HEALTH = {}   # id -> True or False, set by POST /test/health
server.providers = lambda: [{**p, "health": {"ok": HEALTH[p["id"]]} if p["id"] in HEALTH else None} for p in PLAYERS]


OLD = []
GUEST = []
LOCAL = []   # not empty: the visitor is "this PC", without a sign-in
BEFORE = []   # not empty: /api/server is unknown, as in the version before


class Handler(server.Handler):
    def who(self):
        return {"id": "1", "login": "owner", "guest": bool(GUEST), "local": bool(LOCAL)}

    def handle_route(self):
        if self.path == "/test/reset":
            self.body()
            OLD.clear()
            HEALTH.clear()
            GUEST.clear()
            LOCAL.clear()
            BEFORE.clear()
            for kv in (server.progress, server.watch.files, server.my_list):
                kv.data.clear()
            return self.json(200, {})
        if self.path == "/test/health":
            HEALTH.update(self.body())
            return self.json(200, {})
        if self.path == "/test/before":
            BEFORE[:] = [1] if self.body().get("on") else []
            return self.json(200, {})
        if self.path == "/api/server" and BEFORE:
            self.body()
            return self.json(404, {"error": "Not found"})
        if self.path == "/test/local":
            self.body()
            LOCAL.append(1)
            return self.json(200, {})
        if self.path == "/test/guest":   # from now on the visitor is a guest
            self.body()
            GUEST.append(1)
            return self.json(200, {})
        if self.path == "/test/watch":
            return self.json(200, server.watch.all())
        if self.path == "/test/old":   # from now on the state looks as it did before December 2026
            self.body()
            OLD.append({})
            return self.json(200, {})
        if self.path == "/test/opened":
            return self.json(200, OLD[-1])
        return super().handle_route()

    def body(self):
        data = super().body()
        if OLD and data.get("open"):
            OLD.append(data)
        return data

    def json(self, status, data, extra=None):
        if OLD and self.path.startswith("/api/meta"):
            data = {**data, "state": {k: v for k, v in data["state"].items() if k in ("listed", "seen", "s", "e", "t", "d")}}
        return super().json(status, data, extra)


site = server.Server(("127.0.0.1", 0), Handler)
port = site.server_address[1]
site.hostname, site.local_hosts = "west.test", {f"127.0.0.1:{port}"}
site.hosts = {"west.test"} | site.local_hosts
print(json.dumps({"port": port, "at": time.time()}), flush=True)
site.serve_forever()
