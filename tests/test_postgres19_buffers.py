"""Lesson 5: tinypg's buffer pool against PostgreSQL 19.0's, step by step
(tools/record_buffers.py): after each step every one of the 16 buffers
holds the same page with the same usage count, pins and dirty flag, and
each read counts the same hits, reads and writes as EXPLAIN (BUFFERS)."""

import json
import os
import unittest

from tinypg.cli import replay_buffers

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_buffers.json")


class Postgres19BuffersTest(unittest.TestCase):
    def test_replay(self):
        with open(FIXTURE) as f:
            fixture = json.load(f)
        seen = {"victims": 0, "written": 0, "skipped": 0}

        def step(n, st, pool, info):
            self.assertEqual(pool.snapshot(), st["after"], f"step {n}: {st['do']}")
            if st["do"] == "read":
                self.assertEqual(info["counts"], st["explain"], f"step {n}")
                seen["victims"] += any(a == "victim" for a, _ in info["sweep"])
                seen["skipped"] += any(a == "pinned" for a, _ in info["sweep"])
                seen["written"] += info["counts"].get("written", 0)
            if st["do"] == "evict":
                self.assertEqual(info["result"], (False, False))

        replay_buffers(fixture, step)
        # the recording shows each case at least once
        self.assertGreater(seen["victims"], 40)
        self.assertGreater(seen["skipped"], 0)
        self.assertEqual(seen["written"], 1)


if __name__ == "__main__":
    unittest.main()
