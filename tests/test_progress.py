"""Places, watched marks and watching again, through the server's functions and its HTTP routes. The rules themselves
are tested in test_watch_state.py, the two tables in test_watch_store.py."""
import http.client
import json
import threading
import time
import unittest
from unittest import mock

from test_server import DAY, FILM, SHOW, Case, server


class Progress(Case):
    def test_opening_again_keeps_the_place(self):
        server.record("movie", FILM, 0, 0, 3000, 6000)
        server.record("movie", FILM, 0, 0, opened=True)
        self.assertEqual(server.state_of("movie", FILM)["up"]["t"], 3000)
        self.assertEqual(self.next(FILM)["t"], 3000)

    def test_marking_an_old_episode_keeps_the_place(self):
        server.record("series", SHOW, 2, 1, 900, 2400)
        server.set_seen("series", SHOW, 1, 1, True)
        up = self.next()
        self.assertEqual((up["s"], up["e"], up["t"]), (2, 1, 900))

    def test_a_film_watched_again_resumes(self):
        server.record("movie", FILM, 0, 0, 5900, 6000, True)
        self.assertIsNone(self.next(FILM))
        time.sleep(0.002)
        server.record("movie", FILM, 0, 0, 1200, 6000)
        self.assertEqual(self.next(FILM)["t"], 1200)

    def test_a_series_watched_again_resumes_and_goes_on(self):
        server.set_seen("series", SHOW, 2, 3, True, upto=True)
        self.assertIsNone(self.next())
        time.sleep(0.002)
        server.record("series", SHOW, 1, 1, 1200, 2400)
        up = self.next()
        self.assertEqual((up["s"], up["e"], up["t"]), (1, 1, 1200))
        time.sleep(0.002)
        server.record("series", SHOW, 1, 1, 2390, 2400, True)
        up = self.next()
        self.assertEqual((up["s"], up["e"], up["t"]), (1, 2, 0))

    def test_new_episodes_are_counted(self):
        now = time.time()
        eps = [{"s": 1, "e": e, "at": now - (20 - 5 * e) * DAY} for e in (1, 2, 3, 4)]   # 3 and 4 aired this week
        doc = server.watch_state.blank()
        server.watch_state.apply(doc, {"do": "seen", "units": ["1:1", "1:2"], "at": 1})
        self.assertEqual(server.next_up(doc, eps, now + 1), (eps[2], 2))

    def test_an_extra_is_offered_only_under_way(self):
        eps = [{"s": 1, "e": 1, "at": 1}, {"s": 0, "e": 1, "at": 1}]
        doc = server.watch_state.blank()
        server.watch_state.apply(doc, {"do": "open", "unit": "0:1", "at": 10})
        self.assertEqual(server.next_up(doc, eps, 100)[0], eps[0])
        server.watch_state.apply(doc, {"do": "play", "unit": "0:1", "t": 300, "d": 900, "at": 20})
        self.assertEqual(server.next_up(doc, eps, 100)[0], eps[1])

    def test_hidden_until_played_again(self):
        server.record("movie", FILM, 0, 0, 3000, 6000)
        server.hide(FILM)
        self.assertIsNone(self.next(FILM))
        time.sleep(0.002)
        server.record("movie", FILM, 0, 0, 3100, 6000)
        self.assertEqual(self.next(FILM)["t"], 3100)

    def test_hiding_an_unknown_title_makes_nothing(self):
        server.hide(FILM)
        self.assertEqual(server.library()["history"], [])

    def test_a_source_down_costs_no_place(self):
        with mock.patch.object(server, "fetch_json", side_effect=server.Upstream("down")):
            server.record("series", SHOW, 1, 2, 900, 2400)
        self.assertEqual(server.state_of("series", SHOW)["places"]["1:2"][:2], [900, 2400])


class Routes(Case):
    def setUp(self):
        super().setUp()
        self.user = {"id": "1", "login": "owner", "guest": False}
        patch = mock.patch.object(server.Handler, "who", lambda _self: self.user)
        patch.start()
        self.addCleanup(patch.stop)
        self.site = server.Server(("127.0.0.1", 0), server.Handler)
        self.port = self.site.server_address[1]
        self.site.hostname, self.site.local_hosts = "west.test", {f"127.0.0.1:{self.port}"}
        self.site.hosts = {"west.test"} | self.site.local_hosts
        threading.Thread(target=self.site.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True).start()
        self.addCleanup(self.site.server_close)
        self.addCleanup(self.site.shutdown)

    def call(self, path, body=None):
        c = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        c.request("POST" if body is not None else "GET", path, json.dumps(body) if body is not None else None)
        r = c.getresponse()
        out = r.status, json.loads(r.read())
        c.close()
        return out

    def play(self, t, **more):
        return self.call("/api/progress", {"type": "movie", "id": FILM, "t": t, "d": 6000, **more})

    def place(self):
        return self.call(f"/api/meta?type=movie&id={FILM}")[1]["state"]["up"]["t"]

    def test_a_page_from_before_opens_without_moving_the_place(self):
        self.play(3000)
        self.call("/api/progress", {"type": "movie", "id": FILM, "s": 0, "e": 0, "t": 0, "d": 0, "ended": False})
        self.assertEqual(self.place(), 3000)

    def test_a_report_that_waited_offline_loses_to_a_newer_one(self):
        self.play(3000, sid="tv", n=1)
        self.play(900, sid="phone", n=1, age=3600_000)
        self.assertEqual(self.place(), 3000)

    def test_the_number_decides_within_a_page(self):
        self.play(3000, sid="tv", n=5)
        self.play(2900, sid="tv", n=4)
        self.assertEqual(self.place(), 3000)

    def test_an_age_from_the_future_is_now(self):
        self.play(3000, sid="tv", n=1, age=-9e9)
        self.play(3100, sid="phone", n=1)
        self.assertEqual(self.place(), 3100)

    def test_bad_values_are_refused(self):
        for more in ({"sid": "a b"}, {"sid": 5}, {"n": -1}, {"age": "x"}, {"age": True}):
            self.assertEqual(self.play(10, **more)[0], 400, more)

    def test_a_guest_changes_and_sees_nothing(self):
        self.play(3000)
        self.user = {**self.user, "guest": True}
        self.assertEqual(self.play(10, sid="g", n=1), (200, {"guest": True}))
        self.assertEqual(self.call("/api/seen", {"type": "movie", "id": FILM, "on": True})[0], 403)
        self.assertEqual(self.call(f"/api/meta?type=movie&id={FILM}")[1]["state"]["up"], None)
        self.user = {**self.user, "guest": False}
        self.assertEqual(self.place(), 3000)


class SourceDown(Case):
    def test_a_mark_without_the_episode_list_does_not_say_all_caught_up(self):
        with mock.patch.object(server, "fetch_json", side_effect=server.Upstream("down")):
            answer = server.set_seen("series", SHOW, 1, 1, True)
        self.assertNotIn("up", answer)   # the page then works it out from the episodes it has


if __name__ == "__main__":
    unittest.main()
