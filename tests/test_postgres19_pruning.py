"""Lesson 13: tinypg's pruning against PostgreSQL 19.0's
(tools/record_pruning.py). Every recorded statement that reads the table
is replayed with tinypg's own snapshots and horizons: whether
heap_page_prune_opt() pruned must match the WAL, the plan must match the
PRUNE_ON_ACCESS record, and after each read the page must be the
server's, byte for byte but for pd_lsn and the checksum. The index scan
must follow the HOT chains to the rows the server returned."""

import json
import os
import unittest

from tinypg.cli import replay_pruning
from tinypg.page import LP_DEAD, LP_REDIRECT, LP_UNUSED, PD_HAS_FREE_LINES

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_pruning.json")


class Postgres19PruningTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.steps = []

        def on_event(ev, r, same):
            self.assertTrue(same, f"{ev['s']}: {ev['sql']}")
            self.steps.append((ev, r))

        self.assertTrue(replay_pruning(self.fixture, on_event))

    def reads(self):
        return [(ev, r) for ev, r in self.steps if ev["do"] == "read"]

    def test_two_reads_prune(self):
        pruned = [ev["s"] for ev, r in self.steps if r["decision"] and r["decision"].plan]
        self.assertEqual(pruned, ["D", "C"])

    def test_held_back_by_the_oldest_snapshot(self):
        (_, first), (_, second), *_ = self.reads()
        self.assertEqual(first["decision"].why, "prune_xid not removable")
        self.assertEqual((first["decision"].prune_xid, first["decision"].horizon), (665, 665))
        # after R commits, C's backend doesn't recompute: its snapshot's
        # xmin is the same as the last time it did
        self.assertEqual(second["decision"].why, "prune_xid not removable")
        self.assertFalse(second["decision"].recomputed)

    def test_first_prune_keeps_what_s_can_see(self):
        _, r = self.reads()[2]
        plan, page = r["decision"].plan, r["page"]
        self.assertEqual((plan.redirected, plan.dead, plan.unused), ([(1, 5)], [], [4, 10]))
        self.assertEqual(page.item_id(1), (5, LP_REDIRECT, 0))
        self.assertEqual(page.header().prune_xid, 670)
        self.assertEqual(page.max_offset(), 9)            # lp 10 truncated away

    def test_second_prune(self):
        _, r = self.reads()[3]
        plan, page = r["decision"].plan, r["page"]
        self.assertEqual(plan.dead, [2, 3])
        self.assertEqual([page.item_id(n).flags for n in (2, 3, 5)], [LP_DEAD, LP_DEAD, LP_UNUSED])
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)
        self.assertEqual(page.header().prune_xid, 0)
        self.assertFalse(plan.do_set_vm)                  # LP_DEAD items stop it

    def test_index_scan_follows_the_redirect(self):
        ev, r = self.steps[-1]
        self.assertEqual([(ctid, path) for ctid, path, *_ in r["found"]],
                         [("(0,1)", [1, 4]), ("(0,6)", [6])])


if __name__ == "__main__":
    unittest.main()
