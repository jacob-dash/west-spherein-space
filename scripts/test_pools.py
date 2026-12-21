"""The lookup pools are bounded (Review 13): past the cap a submit fails fast with Upstream, and a job that waited
too long for a worker is dropped unrun. No network, no database: the jobs are local functions.

    SPHERE_PG=off WESTVIEWER_DATA=<empty temp dir> python scripts/test_pools.py

Importing server.py sends stdout/stderr to server.log in WESTVIEWER_DATA, so the results are there; the exit code
is 0 when every test passed.
"""
import os
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

os.environ.setdefault("SPHERE_PG", "off")
os.environ.setdefault("WESTVIEWER_DATA", tempfile.mkdtemp(prefix="west-test-"))
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import server  # noqa: E402


class BoundedPools(unittest.TestCase):
    def test_live_pools_refuse_past_their_cap(self):
        for p in (server.pool, server.bulk):
            gate, futures = threading.Event(), []
            try:
                for _ in range(p.cap):
                    futures.append(p.submit(gate.wait, 5))
                t0 = time.monotonic()
                extra = p.submit(gate.wait, 5)
                self.assertTrue(extra.done(), f"{p.name}: a submit past the cap fails at once")
                self.assertLess(time.monotonic() - t0, 0.5)
                with self.assertRaises(server.Upstream):
                    extra.result(0)
            finally:
                gate.set()
            for f in futures:
                f.result(5)
            deadline = time.monotonic() + 2
            while p.pending and time.monotonic() < deadline:
                time.sleep(0.01)
            self.assertEqual(p.pending, 0, f"{p.name}: the count goes back to zero")
            p.submit(lambda: None).result(2)   # and it takes work again

    def test_job_that_waited_too_long_is_dropped(self):
        p = server.BoundedPool(workers=1, cap=10, max_wait=0.2, name="t")
        gate, ran = threading.Event(), []
        blocker = p.submit(gate.wait, 5)
        late = p.submit(ran.append, "late")
        time.sleep(0.4)   # longer than max_wait in the queue
        gate.set()
        blocker.result(2)
        with self.assertRaises(server.Upstream):
            late.result(2)
        self.assertEqual(ran, [], "the expired job never ran")
        self.assertEqual(p.submit(lambda: 7).result(2), 7, "a fresh job still runs")

    def test_gather_falls_back_for_refused_jobs(self):
        p = server.BoundedPool(workers=1, cap=1, max_wait=5, name="t2")
        gate = threading.Event()
        try:
            jobs = {"a": p.submit(gate.wait, 5), "b": p.submit(lambda: "never")}
            out = server.gather(jobs, 0.1, lambda k: f"cached-{k}")
        finally:
            gate.set()
        self.assertEqual(out["b"], "cached-b", "a refused lookup uses the cached copy")


if __name__ == "__main__":
    unittest.main(verbosity=2)
