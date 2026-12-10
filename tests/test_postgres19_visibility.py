"""Lesson 12: tinypg's visibility rules and hint bits against PostgreSQL
19.0's (tools/record_visibility.py). Every recorded read, replayed with
tinypg's own snapshots, must return the rows the server returned and leave
the page exactly as the server's was after the read: the same hint bits
set, and the same ones held back. The read after the checkpoint must log
the page whole at the same place."""

import json
import os
import tempfile
import unittest

from tinypg.cli import replay_visibility
from tinypg.versions import HEAP_XMAX_COMMITTED, HEAP_XMIN_COMMITTED

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_visibility.json")


class Postgres19VisibilityTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)

    def replay(self):
        reads = []

        def on_read(ev, r, same):
            self.assertTrue(same, f"{ev['s']}: {ev['sql']}: tinypg {r}")
            reads.append((ev, r))

        with tempfile.TemporaryDirectory() as d:
            self.assertTrue(replay_visibility(self.fixture, on_read, d))
        return reads

    def test_every_read_matches(self):
        reads = self.replay()
        self.assertEqual(len(reads), 10)
        self.assertEqual([r["changed"] for _, r in reads],
                         [True, True, False, False, False, False, False, False, False, True])

    def test_hints_held_back_until_the_flush(self):
        *_, (_, before), (_, after) = self.replay()
        held = {off: refused for off, (_, _, refused) in before["cases"].items() if refused}
        self.assertEqual(held, {2: [HEAP_XMAX_COMMITTED], 6: [HEAP_XMIN_COMMITTED]})
        self.assertEqual(after["cases"][2][1], HEAP_XMAX_COMMITTED)
        self.assertEqual(after["cases"][6][1], HEAP_XMIN_COMMITTED)
        self.assertEqual(after["logged"], (self.fixture["fpi"]["start"], self.fixture["fpi"]["end"]))

    def test_the_old_snapshot_sets_nothing_new(self):
        reads = self.replay()
        r_reads = [r for ev, r in reads if ev["s"] == "R"]
        self.assertEqual([r["cases"][1][1] for r in r_reads], [HEAP_XMIN_COMMITTED, 0])
        self.assertTrue(all(not r["cases"][off][1] for r in r_reads for off in (2, 3)))


if __name__ == "__main__":
    unittest.main()
