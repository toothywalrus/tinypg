"""Lesson 14: tinypg's VACUUM against PostgreSQL 19.0's
(tools/record_vacuum.py). Each recorded VACUUM of accounts is replayed on
the page and index entries the server had just before it, with OldestXmin
from tinypg's own proc array: the report lines, the page after it (but
pd_lsn and the checksum), the index entries left and the three phases'
WAL records must all match. For the 100-page table, the bypass decision
must match."""

import json
import os
import unittest

from tinypg.cli import replay_vacuum
from tinypg.page import LP_DEAD, LP_NORMAL, LP_REDIRECT, LP_UNUSED, PD_ALL_VISIBLE

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_vacuum.json")


class Postgres19VacuumTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.fixture["status"] = {int(k): v for k, v in self.fixture["status"].items()}
        self.steps = []

        def on_event(ev, r, same):
            self.assertTrue(same, f"{ev['s']}: {ev['sql']}")
            self.steps.append((ev, r))

        self.assertTrue(replay_vacuum(self.fixture, on_event))
        self.first, self.second, self.ledger = (r for _, r in self.steps)

    def test_first_vacuum_is_held_back_by_the_snapshot(self):
        r = self.first
        self.assertEqual(r["cutoff"], 673)
        self.assertEqual(r["report"].recently_dead_tuples, 1)
        self.assertEqual(r["page"].item_id(9).flags, LP_NORMAL)
        self.assertFalse(r["page"].header().flags & PD_ALL_VISIBLE)

    def test_first_vacuum_phases(self):
        r = self.first
        (_, plan), = r["report"].passes
        # the aborted insert (lp 23) and the old version of 12 go dead with the
        # deleted rows; the HOT chain's root becomes a redirect
        self.assertEqual(sorted(plan.deadoffsets), [3, 4, 12, 23])
        self.assertEqual(plan.redirected, [(15, 22)])
        self.assertEqual(r["before"].item_id(23).flags, LP_NORMAL)
        # four index entries: 3, 4, 12 and the aborted 21, at (0,23)
        self.assertEqual(r["report"].index_deleted["accounts_pkey"], [3, 4, 12, 21])
        self.assertEqual([r["page"].item_id(n).flags for n in (3, 4, 12, 15)],
                         [LP_UNUSED, LP_UNUSED, LP_UNUSED, LP_REDIRECT])
        self.assertEqual(r["page"].max_offset(), 22)         # lp 23 truncated away

    def test_no_lp_dead_left(self):
        for r in (self.first, self.second):
            page = r["page"]
            self.assertNotIn(LP_DEAD, [page.item_id(n).flags
                                       for n in range(1, page.max_offset() + 1)])

    def test_second_vacuum_sets_all_visible(self):
        r = self.second
        self.assertEqual(r["cutoff"], 674)
        self.assertEqual(r["report"].cleanup, [(0, [9], True, 671)])
        self.assertTrue(r["page"].header().flags & PD_ALL_VISIBLE)
        self.assertEqual(r["page"].header().prune_xid, 0)
        self.assertEqual(len(r["index"].entries), 17)

    def test_wal_records_in_phase_order(self):
        self.assertEqual([w["type"] for w in self.second["wal"]],
                         ["PRUNE_VACUUM_SCAN", "VACUUM", "PRUNE_VACUUM_CLEANUP"])

    def test_bypass(self):
        self.assertEqual(self.ledger["bypass"], (100, 1, True))


if __name__ == "__main__":
    unittest.main()
