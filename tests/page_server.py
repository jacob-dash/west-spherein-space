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
            "tv": "https://player.test/tv/{imdb}/{s}/{e}?startAt={t}"}]
server.providers = lambda: [{**p, "health": None} for p in PLAYERS]


class Handler(server.Handler):
    def who(self):
        return {"id": "1", "login": "owner", "guest": False}

    def handle_route(self):
        if self.path == "/test/reset":
            self.body()
            for kv in (server.progress, server.watch.files, server.my_list):
                kv.data.clear()
            return self.json(200, {})
        if self.path == "/test/watch":
            return self.json(200, server.watch.all())
        return super().handle_route()


site = server.Server(("127.0.0.1", 0), Handler)
port = site.server_address[1]
site.hostname, site.local_hosts = "west.test", {f"127.0.0.1:{port}"}
site.hosts = {"west.test"} | site.local_hosts
print(json.dumps({"port": port, "at": time.time()}), flush=True)
site.serve_forever()
