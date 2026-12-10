"""Lesson 11: tinypg's snapshots against PostgreSQL 19.0's
(tools/record_snapshots.py). The recorded sessions, replayed through
tinypg's proc array, must take the snapshots pg_current_snapshot() showed,
see the rows the server's SELECTs returned, give out the same xids, and
leave pg_stat_activity's backend_xmin and the subtransaction cache as the
server reported them."""

import json
import os
import unittest

from tinypg.cli import replay_snapshots

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_snapshots.json")


class Postgres19SnapshotsTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)

    def test_every_answer_matches(self):
        seen = []

        def on_event(ev, got, same, world):
            if got is not None:
                seen.append(ev["do"])
                self.assertTrue(same, f"{ev['s']}: {ev['sql']}: tinypg {got}")

        self.assertTrue(replay_snapshots(self.fixture, on_event))
        self.assertEqual(seen.count("read"), 10)
        self.assertEqual(seen.count("write"), 9)
        self.assertEqual(seen.count("count"), 2)
        self.assertEqual((seen.count("subxact"), seen.count("activity")), (2, 1))

    def test_the_snapshots_recorded(self):
        snaps = [ev["snapshot"] for ev in self.fixture["events"] if "snapshot" in ev]
        self.assertEqual(snaps, ["664:664:", "664:664:", "664:666:664", "664:666:",
                                 "664:666:664", "664:666:664", "666:666:", "664:666:664",
                                 "668:668:", "668:668:", "669:742:669", "742:742:"])


if __name__ == "__main__":
    unittest.main()
