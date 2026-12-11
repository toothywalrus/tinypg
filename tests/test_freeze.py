"""Unit tests for tinypg.freeze: xid ages and limits on the 2^32 circle,
VACUUM's freeze cutoffs, freeze plans, the page-level decision."""

import unittest

from tinypg.freeze import (PageFreeze, page_will_freeze, prepare_freeze_tuple,
                           set_transaction_id_limit, vacuum_get_cutoffs, visible_after, xid_age)
from tinypg.versions import (HEAP_XMAX_EXCL_LOCK, HEAP_XMAX_INVALID, HEAP_XMAX_IS_MULTI,
                             HEAP_XMAX_LOCK_ONLY)
from tinypg.visibility import HEAP_XMIN_COMMITTED, HEAP_XMIN_FROZEN


def tup(xmin, xmax=0, infomask=HEAP_XMIN_COMMITTED | HEAP_XMAX_INVALID):
    return {"xmin": xmin, "xmax": xmax, "infomask": infomask, "infomask2": 2}


def cutoffs(next_xid=1000, freeze=False, relfrozenxid=500, next_mxid=1, relminmxid=1):
    return vacuum_get_cutoffs(relfrozenxid, relminmxid, next_xid, next_xid, next_mxid,
                              next_mxid, freeze)[0]


class CircleTest(unittest.TestCase):
    def test_age(self):
        self.assertEqual(xid_age(670, 680), 10)
        self.assertEqual(xid_age(676, 2**31 + 2**20), -2146435748)
        self.assertEqual(xid_age(2, 680), 2**31 - 1)          # FrozenTransactionId

    def test_limits(self):
        lim = set_transaction_id_limit(654)
        self.assertEqual(lim, (200000654, 2047484301, 2144484301, 2147484301))
        self.assertEqual(set_transaction_id_limit(2**31).wrap, 2**32 - 1)
        self.assertEqual(set_transaction_id_limit(2**31 + 1).wrap, 3)   # 0 + 3: skips 0 to 2

    def test_visible_after(self):
        self.assertTrue(visible_after(676, HEAP_XMIN_COMMITTED, 700))
        self.assertFalse(visible_after(676, HEAP_XMIN_COMMITTED, 2**31 + 2**20))
        self.assertTrue(visible_after(675, HEAP_XMIN_FROZEN, 2**31 + 2**20))


class CutoffsTest(unittest.TestCase):
    def test_plain(self):
        c, aggressive = vacuum_get_cutoffs(666, 1, 670, 670, 1, 1)
        self.assertEqual(c.freeze_limit, 670 - 50_000_000 + 2**32)
        self.assertFalse(aggressive)

    def test_freeze_option(self):
        c, aggressive = vacuum_get_cutoffs(666, 1, 670, 670, 2, 2, freeze=True)
        self.assertEqual((c.freeze_limit, c.multixact_cutoff), (670, 2))
        self.assertTrue(aggressive)

    def test_old_table_is_aggressive(self):
        self.assertTrue(vacuum_get_cutoffs(1000, 1, 150_001_000, 150_001_000, 1, 1)[1])
        self.assertFalse(vacuum_get_cutoffs(1001, 1, 150_001_000, 150_001_000, 1, 1)[1])

    def test_freeze_limit_never_after_oldest_xmin(self):
        c, _ = vacuum_get_cutoffs(3, 1, 100_000_000, 10, 1, 1)
        self.assertEqual(c.freeze_limit, 10)


class PlanTest(unittest.TestCase):
    def test_old_xmin_gets_a_plan(self):
        pf = PageFreeze(1000, 1)
        plan, totally = prepare_freeze_tuple(1, tup(900), cutoffs(), pf, {})
        self.assertEqual(plan.infomask & HEAP_XMIN_FROZEN, HEAP_XMIN_FROZEN)
        self.assertTrue(totally)
        self.assertFalse(pf.freeze_required)          # 900 is not older than FreezeLimit
        self.assertEqual((pf.nofreeze_relfrozenxid, pf.conflict_xid), (900, 900))

    def test_recent_xmin_has_none(self):
        plan, totally = prepare_freeze_tuple(1, tup(1000), cutoffs(), PageFreeze(1000, 1), {})
        self.assertIsNone(plan)
        self.assertFalse(totally)

    def test_frozen_already(self):
        mask = HEAP_XMIN_FROZEN | HEAP_XMAX_INVALID
        plan, totally = prepare_freeze_tuple(1, tup(900, infomask=mask), cutoffs(),
                                             PageFreeze(1000, 1), {})
        self.assertIsNone(plan)
        self.assertTrue(totally)

    def test_frozen_xmin_does_not_count(self):
        """A frozen tuple locked by a recent transaction: its old xmin is
        gone, so it neither forces freezing nor holds relfrozenxid back."""
        mask = HEAP_XMIN_FROZEN | HEAP_XMAX_LOCK_ONLY | HEAP_XMAX_EXCL_LOCK
        pf = PageFreeze(60_000_000, 1)
        plan, totally = prepare_freeze_tuple(1, tup(9_000_000, 60_000_000, mask),
                                             cutoffs(60_000_000, relfrozenxid=3), pf, {})
        self.assertIsNone(plan)
        self.assertFalse(totally or pf.freeze_required)
        self.assertEqual(pf.nofreeze_relfrozenxid, 60_000_000)

    def test_older_than_freeze_limit_is_required(self):
        pf = PageFreeze(60_000_000, 1)
        prepare_freeze_tuple(1, tup(9_000_000), cutoffs(60_000_000, relfrozenxid=3), pf, {})
        self.assertTrue(pf.freeze_required)

    def test_old_lock_only_multixact_goes(self):
        mask = HEAP_XMIN_COMMITTED | HEAP_XMAX_IS_MULTI | HEAP_XMAX_LOCK_ONLY | HEAP_XMAX_EXCL_LOCK
        pf = PageFreeze(1000, 2)
        plan, totally = prepare_freeze_tuple(
            1, tup(900, 1, mask), cutoffs(freeze=True, next_mxid=2), pf,
            {"1": {"members": [[901, "sh"], [902, "sh"]], "lock_only": True}})
        self.assertEqual((plan.xmax, plan.infomask), (0, HEAP_XMIN_FROZEN | HEAP_XMAX_INVALID))
        self.assertTrue(totally and pf.freeze_required)

    def test_multixact_with_updater_not_done(self):
        mask = HEAP_XMIN_COMMITTED | HEAP_XMAX_IS_MULTI
        with self.assertRaises(NotImplementedError):
            prepare_freeze_tuple(1, tup(900, 1, mask), cutoffs(freeze=True, next_mxid=2),
                                 PageFreeze(1000, 2), {"1": {"members": [], "lock_only": False}})


class DecisionTest(unittest.TestCase):
    def test_required(self):
        pf = PageFreeze(1000, 1)
        pf.freeze_required = True
        self.assertTrue(page_will_freeze(pf, 0, False, False, False, False, False))

    def test_opportunistic(self):
        pf = PageFreeze(1000, 1)
        self.assertTrue(page_will_freeze(pf, 3, True, True, False, False, False))
        self.assertTrue(page_will_freeze(pf, 3, True, False, False, True, True))
        self.assertFalse(page_will_freeze(pf, 3, True, False, False, True, False))
        self.assertFalse(page_will_freeze(pf, 3, False, True, False, False, False))
        self.assertFalse(page_will_freeze(pf, 0, True, True, False, False, False))


if __name__ == "__main__":
    unittest.main()
