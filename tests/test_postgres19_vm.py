"""Lesson 15: tinypg's visibility map against PostgreSQL 19.0's
(tools/record_vm.py). The map is rebuilt from the WAL records each step
wrote and must match the server's map page after every step; the pages
VACUUM scanned and an index-only scan's heap fetches must match too."""

import json
import os
import unittest

from tinypg.cli import replay_vm

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_vm.json")


class Postgres19VmTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.steps = []

        def on_event(ev, r, same):
            self.assertTrue(same, f"{ev['s']}: {ev['sql']}")
            self.steps.append((ev, r))

        self.assertTrue(replay_vm(self.fixture, on_event))

    def of(self, do):
        return [r for ev, r in self.steps if ev["do"] == do]

    def test_reads_set_the_map(self):
        first, second = self.of("ios")
        self.assertEqual((first["heap_fetches"], second["heap_fetches"]), (100, 0))
        self.assertEqual({a[0] for a in first["applied"]}, {"PRUNE_ON_ACCESS"})
        self.assertEqual(first["count"], (100, 0))

    def test_delete_clears_two_pages(self):
        r = [r for ev, r in self.steps if ev["sql"].startswith("DELETE FROM t WHERE id IN (351")][0]
        self.assertEqual([(a[1], a[2]) for a in r["applied"]], [(50, "clear"), (51, "clear")])
        self.assertEqual(r["vm"].data[24 + 12], 0x05)

    def test_scanned_pages(self):
        self.assertEqual([r["scanned"] for r in self.of("vacuum")],
                         [[50, 51, 99], list(range(12)) + [99], list(range(100)), [99]])

    def test_freeze_sets_all_frozen(self):
        self.assertEqual(self.of("vacuum")[2]["count"], (100, 100))


if __name__ == "__main__":
    unittest.main()
