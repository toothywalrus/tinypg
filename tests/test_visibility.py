"""Unit tests for tinypg.visibility: satisfies_mvcc()'s branches and the
hint-bit rules, on headers built by hand."""

import unittest

from tinypg.clog import ABORTED, COMMITTED, IN_PROGRESS
from tinypg.snapshot import Snapshot
from tinypg.versions import (HEAP_XMAX_COMMITTED, HEAP_XMAX_EXCL_LOCK, HEAP_XMAX_INVALID,
                             HEAP_XMAX_LOCK_ONLY, HEAP_XMIN_COMMITTED, HEAP_XMIN_INVALID)
from tinypg.visibility import GroupLSNs, Hints, Reader, satisfies_mvcc

STATUS = {100: COMMITTED, 101: ABORTED, 102: IN_PROGRESS, 103: COMMITTED, 200: IN_PROGRESS}


def reader(snap=Snapshot(102, 103, (102,)), mine=(200,), **kw):
    return Reader(snap._replace(curcid=kw.pop("curcid", snap.curcid)), lambda x: x in mine,
                  lambda x: STATUS.get(x, IN_PROGRESS), **kw)


def check(xmin, xmax=0, mask=HEAP_XMAX_INVALID, cid=0, r=None, page_lsn=0):
    r = r or reader()
    h = {"xmin": xmin, "xmax": xmax, "cid": cid, "infomask": mask}
    hints = Hints(r, page_lsn)
    ok, case = satisfies_mvcc(h, r, hints)
    return ok, hints.set, case


class SatisfiesMVCCTest(unittest.TestCase):
    def test_committed_inserter_gets_its_hint(self):
        self.assertEqual(check(100)[:2], (True, HEAP_XMIN_COMMITTED))

    def test_aborted_inserter(self):
        self.assertEqual(check(101)[:2], (False, HEAP_XMIN_INVALID))
        self.assertEqual(check(101, mask=HEAP_XMIN_INVALID | HEAP_XMAX_INVALID)[:2], (False, 0))

    def test_running_for_the_snapshot_sets_nothing(self):
        self.assertEqual(check(102)[:2], (False, 0))
        self.assertEqual(check(103)[:2], (False, 0))       # committed, but at xmax

    def test_hint_does_not_override_the_snapshot(self):
        ok, _, case = check(103, mask=HEAP_XMIN_COMMITTED | HEAP_XMAX_INVALID)
        self.assertFalse(ok)
        self.assertIn("running for the snapshot", case)

    def test_own_insert_by_command_id(self):
        self.assertTrue(check(200, cid=0, r=reader(curcid=1))[0])
        self.assertFalse(check(200, cid=1, r=reader(curcid=1))[0])

    def test_own_delete_by_command_id(self):
        mask = HEAP_XMIN_COMMITTED
        self.assertTrue(check(100, 200, mask, cid=1, r=reader(curcid=1))[0])
        self.assertFalse(check(100, 200, mask, cid=0, r=reader(curcid=1))[0])

    def test_deleter_outcomes(self):
        mask = HEAP_XMIN_COMMITTED
        self.assertEqual(check(100, 101, mask)[:2], (True, HEAP_XMAX_INVALID))
        self.assertEqual(check(100, 102, mask)[:2], (True, 0))
        self.assertEqual(check(100, 103, mask)[:2], (True, 0))   # at xmax: running for us
        self.assertEqual(check(100, 100, mask)[:2], (False, HEAP_XMAX_COMMITTED))
        ok, _, case = check(100, 100, mask | HEAP_XMAX_COMMITTED)
        self.assertEqual((ok, case), (False, "xmax committed (hint)"))

    def test_a_lock_is_not_a_delete(self):
        for lock in (HEAP_XMAX_LOCK_ONLY, HEAP_XMAX_EXCL_LOCK):
            self.assertTrue(check(100, 100, HEAP_XMIN_COMMITTED | lock)[0])


class CommitLSNTest(unittest.TestCase):
    def test_group_lsn_holds_back_a_neighbour(self):
        lsns = GroupLSNs()
        lsns.async_commit([97], 5000)              # 96..127 share a group
        self.assertEqual((lsns(100), lsns(95)), (5000, 0))
        r = reader(commit_lsn=lsns, flushed=4000)
        self.assertEqual(check(100, r=r)[:2], (True, 0))
        r = reader(commit_lsn=lsns, flushed=5000)
        self.assertEqual(check(100, r=r)[:2], (True, HEAP_XMIN_COMMITTED))

    def test_page_lsn_past_the_commit_allows_it(self):
        lsns = GroupLSNs()
        lsns.async_commit([100], 5000)
        r = reader(commit_lsn=lsns, flushed=4000)
        self.assertEqual(check(100, r=r, page_lsn=6000)[1], HEAP_XMIN_COMMITTED)

    def test_aborts_are_never_held_back(self):
        lsns = GroupLSNs()
        lsns.async_commit([100], 5000)
        r = reader(commit_lsn=lsns, flushed=0)
        self.assertEqual(check(101, r=r)[1], HEAP_XMIN_INVALID)


if __name__ == "__main__":
    unittest.main()
