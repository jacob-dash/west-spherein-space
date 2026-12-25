"""The table `watch` beside the old table `progress`, on a throwaway PostgreSQL. Skipped without one:

    SPHERE_TEST_DATABASE_URL=postgresql://... python -m unittest tests/test_watch_store.py     (never the live one)

Both tables in that database are emptied. The version before this one is played by KV.change_one on `progress`, which
is what it used, with its record() and set_seen() reduced to what they wrote."""
import os
import subprocess
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

URL = os.environ.get("SPHERE_TEST_DATABASE_URL")
FILM, SHOW = "tt0000002", "tt0000001"

if URL and os.environ.get("WEST_STORE_TEST") != "1":
    class Store(unittest.TestCase):
        def test_in_its_own_process(self):
            """server.py picks its storage when it is imported, and the other tests import it with files."""
            env = {**os.environ, "WEST_STORE_TEST": "1", "DATABASE_URL": URL, "WESTVIEWER_DATA": tempfile.mkdtemp(),
                   "SPHERE_LOG_STDOUT": "1"}
            for name in ("SPHERE_PG", "DATABASE_POOL_URL"):
                env.pop(name, None)
            r = subprocess.run([sys.executable, __file__], env=env, capture_output=True, text=True, timeout=120)
            self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
elif URL:
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    import server

    server.title_info = lambda kind, mid: (None, {"type": kind, "name": mid, "poster": "", "bg": "", "year": ""})

    def old_record(kind, mid, s, e, t, d, done=False):
        def go(entry):
            entry.setdefault("seen", {})
            entry.update({"type": kind, "name": mid, "poster": "", "bg": "", "year": "", "s": s, "e": e, "t": t, "d": d,
                          "at": int(time.time()), "hidden": False})
            if done:
                entry["seen"]["movie" if kind == "movie" else f"{s}:{e}"] = int(time.time())
                entry["t"] = 0
        server.progress.change_one(mid, go)

    class Store(unittest.TestCase):
        def setUp(self):
            self.assertTrue(server.DB.ready.wait(20), server.DB.problem)
            with server.DB.conn() as c:
                c.execute("truncate watch, progress")

        def places(self):
            return {k: v[:2] for k, v in server.state_of("series", SHOW)["places"].items()}

        def rows(self, table):
            with server.DB.conn() as c:
                return dict(c.execute(f"select key, value from {table}").fetchall())

        def test_an_old_row_is_read_and_then_taken_over(self):
            old_record("series", SHOW, 1, 3, 700, 2400)
            self.assertEqual(self.places(), {"1:3": [700, 2400]})
            self.assertEqual(self.rows("watch"), {}, "reading writes nothing")
            server.record("series", SHOW, 1, 4, 500, 2400)
            self.assertEqual(self.places(), {"1:3": [700, 2400], "1:4": [500, 2400]})

        def test_the_old_table_follows(self):
            server.record("movie", FILM, 0, 0, 3000, 6000)
            old = self.rows("progress")[FILM]
            self.assertEqual((old["type"], old["s"], old["e"], old["t"], old["d"], old["seen"], old["hidden"]),
                             ("movie", 0, 0, 3000, 6000, {}, False))

        def test_rolled_back_and_forward_again(self):
            server.record("series", SHOW, 1, 1, 2390, 2400)
            server.record("series", SHOW, 1, 2, 800, 2400)
            old_record("series", SHOW, 1, 2, 2300, 2400, done=True)
            old_record("series", SHOW, 1, 3, 400, 2400)
            state = server.state_of("series", SHOW)
            self.assertEqual((sorted(state["seen"]), self.places()), (["1:1", "1:2"], {"1:3": [400, 2400]}))
            server.record("series", SHOW, 1, 3, 600, 2400)
            state = server.state_of("series", SHOW)
            self.assertEqual((sorted(state["seen"]), self.places()), (["1:1", "1:2"], {"1:3": [600, 2400]}))

        def test_a_picked_server_survives_the_old_version(self):
            server.record("series", SHOW, 1, 1, 500, 2400)
            server.set_server("series", SHOW, "vidsrc", False)
            old_record("series", SHOW, 1, 2, 300, 2400)
            server.record("series", SHOW, 1, 2, 400, 2400)
            self.assertEqual(server.state_of("series", SHOW)["server"], {"id": "vidsrc", "well": False})

        def test_first_saves_at_the_same_moment_all_count(self):
            jobs = [threading.Thread(target=server.set_seen, args=("series", SHOW, 1, e, True)) for e in range(1, 9)]
            for j in jobs:
                j.start()
            for j in jobs:
                j.join(20)
            self.assertEqual(len(server.state_of("series", SHOW)["seen"]), 8)

        def test_first_save_beside_the_old_version(self):
            """The old replica has inserted its first row and not committed yet."""
            import psycopg
            with psycopg.connect(URL) as old:
                old.execute("insert into progress (key, value) values (%s, %s)", (SHOW, server.sphere_pg.Jsonb(
                    {"type": "series", "name": "x", "s": 1, "e": 1, "t": 0, "d": 2400, "at": int(time.time()), "seen": {"1:1": int(time.time())}})))
                job = threading.Thread(target=server.record, args=("series", SHOW, 1, 2, 500, 2400))
                job.start()
                time.sleep(0.4)
                old.commit()
                job.join(10)
            state = server.state_of("series", SHOW)
            self.assertEqual((state["seen"], state["places"]["1:2"][:2]), (["1:1"], [500, 2400]))

        def test_hiding_an_unknown_title_makes_no_row(self):
            server.hide(FILM)
            self.assertEqual((self.rows("watch"), self.rows("progress")), ({}, {}))

        def test_all_reads_both_tables(self):
            old_record("movie", FILM, 0, 0, 3000, 6000)
            server.record("series", SHOW, 1, 1, 500, 2400)
            self.assertEqual({k: v["last"]["unit"] for k, v in server.watch.all().items()}, {FILM: "movie", SHOW: "1:1"})
else:
    @unittest.skip("set SPHERE_TEST_DATABASE_URL to a throwaway database")
    class Store(unittest.TestCase):
        def test_nothing(self):
            pass

if __name__ == "__main__":
    unittest.main()
