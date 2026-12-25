"""West's own behaviour, without a network or a database: the sources are stand-ins and the list and progress live in
JSON files in an empty temporary folder.

    python -m unittest discover -s tests

Importing server.py sends print() to server.log in that folder, so unittest writes to the real stderr as usual."""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest import mock

os.environ["SPHERE_PG"] = "off"
os.environ["WESTVIEWER_DATA"] = tempfile.mkdtemp(prefix="west-test-")
os.environ["SPHERE_LOG_STDOUT"] = "1"
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402

DAY = 86400
SHOW, FILM = "tt0000001", "tt0000002"


def fake_json(url, **_kw):
    """Cinemeta as far as the tests need it: a film and a series of two seasons with three aired episodes each."""
    if "/meta/series/" in url:
        at = lambda n: time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(time.time() - (400 - n) * DAY))  # noqa: E731
        return {"meta": {"id": SHOW, "name": "A Show", "videos": [
            {"season": s, "episode": e, "name": f"Part {e}", "released": at(s * 10 + e)} for s in (1, 2) for e in (1, 2, 3)]}}
    if "/meta/movie/" in url:
        return {"meta": {"id": FILM, "name": "A Film"}}
    if "/search=" in url:
        return {"metas": []}
    raise server.Upstream("no such stand-in")


class Case(unittest.TestCase):
    def setUp(self):
        server.cache = server.TTLCache()
        for kv in (server.progress, server.watch.files, server.my_list):
            kv.data.clear()
        patch = mock.patch.object(server, "fetch_json", fake_json)
        patch.start()
        self.addCleanup(patch.stop)

    def next(self, mid=SHOW):
        return next((x for x in server.continue_watching() if x["id"] == mid), None)


class Search(Case):
    def test_no_results_is_an_answer(self):
        self.assertEqual(server.search("zzqx"), {"movies": [], "series": []})

    def test_both_lookups_failing_is_an_outage(self):
        with mock.patch.object(server, "fetch_json", side_effect=server.Upstream("down")):
            with self.assertRaises(server.Upstream):
                server.search("zzqx")

    def test_half_an_answer_is_not_kept(self):
        def half(url, **_kw):
            if "/series/" in url:
                raise server.Upstream("down")
            return {"metas": [{"id": FILM, "name": "A Film"}]}
        with mock.patch.object(server, "fetch_json", half):
            self.assertEqual(len(server.search("film")["movies"]), 1)
        with mock.patch.object(server, "fetch_json", lambda url, **_kw: {"metas": [{"id": SHOW, "name": "A Show"}]}):
            self.assertEqual(len(server.search("film")["series"]), 1)


class Server(Case):
    """The player ("server") picked for a title."""
    def pick(self, server_id, age=0, sid="phone", n=1, well=False):
        return server.set_server("series", SHOW, server_id, well, age, sid, n)

    def kept(self):
        return server.state_of("series", SHOW)["server"]

    def test_none_is_kept_until_one_is_picked(self):
        self.assertIsNone(self.kept())
        server.record("series", SHOW, 1, 1, 700, 2400)
        self.assertIsNone(self.kept())

    def test_the_latest_pick_counts_whatever_the_order_of_arrival(self):
        self.pick("vidsrc", age=1000, sid="tv")
        self.pick("vidfast", age=60_000)   # waited offline
        self.assertEqual(self.kept(), {"id": "vidsrc", "well": False})
        self.pick("2embed", n=2, well=True)
        self.assertEqual(self.kept(), {"id": "2embed", "well": True})

    def test_it_outlives_progress_and_moves_nothing(self):
        server.record("series", SHOW, 1, 2, 700, 2400)
        before = {k: v for k, v in server.watch.get(SHOW).items()}
        self.pick("vidsrc")
        after = server.watch.get(SHOW)
        after.pop("server")
        self.assertEqual(after, before)
        server.record("series", SHOW, 1, 3, 100, 2400)
        server.set_seen("series", SHOW, 1, 3, True)
        self.assertEqual(self.kept()["id"], "vidsrc")

    def test_an_unknown_server_is_refused(self):
        for bad in ("nope", "", None, ["vidsrc"], {"a": 1}):
            with self.assertRaises(server.Problem):
                self.pick(bad)

    def test_a_player_is_down_only_after_two_tries(self):
        page = (200, b"x" * 1000)
        with mock.patch.object(server, "providers", lambda: server.DEFAULT_PROVIDERS[:1]), mock.patch.object(server.time, "sleep"):
            with mock.patch.object(server, "fetch", side_effect=[server.Upstream("blip"), page]):
                server.check_providers_once()
            self.assertTrue(server.provider_health["vidlink"]["ok"])
            with mock.patch.object(server, "fetch", side_effect=server.Upstream("down")):
                server.check_providers_once()
            self.assertFalse(server.provider_health["vidlink"]["ok"])
        server.provider_health.clear()


class Cache(unittest.TestCase):
    def ask(self, cache, make, n=5):
        out, together = [], threading.Barrier(n)   # all there before the first one's answer, however busy the PC

        def one():
            together.wait(20)
            try:
                out.append(cache.get("k", 60, make))
            except server.Upstream as e:
                out.append(str(e))
        threads = [threading.Thread(target=one) for _ in range(n)]
        started = time.monotonic()
        for t in threads:
            t.start()
        for t in threads:
            t.join(20)
        return out, time.monotonic() - started

    def test_waiting_requests_share_one_failure(self):
        calls = []

        def slow():
            calls.append(1)
            time.sleep(0.4)
            raise server.Upstream("down")
        out, took = self.ask(server.TTLCache(), slow)
        self.assertEqual(out, ["down"] * 5)
        self.assertEqual(len(calls), 1)
        self.assertLess(took, 1.2)

    def test_waiting_requests_share_the_stale_copy(self):
        cache = server.TTLCache()
        cache.data["k"] = (time.time() - 3600, "old")
        calls = []

        def slow():
            calls.append(1)
            time.sleep(0.3)
            raise server.Upstream("down")
        out, _ = self.ask(cache, slow)
        self.assertEqual((out, len(calls)), (["old"] * 5, 1))

    def test_a_failure_is_not_kept(self):
        cache = server.TTLCache()
        with self.assertRaises(server.Upstream):
            cache.get("k", 60, mock.Mock(side_effect=server.Upstream("down")))
        self.assertEqual(cache.get("k", 60, lambda: "up"), "up")


if __name__ == "__main__":
    unittest.main()
