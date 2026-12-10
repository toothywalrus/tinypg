"""Lesson 11: snapshots on cases the recording doesn't reach."""

import unittest

from tinypg.snapshot import (PGPROC_MAX_CACHED_SUBXIDS, READ_COMMITTED, REPEATABLE_READ,
                             Backend, Snapshot, new_world, xid_in_mvcc_snapshot,
                             xid_precedes)


def world(next_xid=1000):
    procs, gen, sub = new_world(next_xid)
    return procs, gen, sub, lambda name: Backend(name, procs, gen, sub)


class SnapshotTest(unittest.TestCase):
    def test_xid_in_mvcc_snapshot(self):
        s = Snapshot(100, 110, (103, 107), (104,))
        self.assertFalse(xid_in_mvcc_snapshot(99, s))      # before xmin: finished
        self.assertTrue(xid_in_mvcc_snapshot(110, s))      # xmax and after: running
        self.assertTrue(xid_in_mvcc_snapshot(500, s))
        self.assertTrue(xid_in_mvcc_snapshot(103, s))      # listed
        self.assertTrue(xid_in_mvcc_snapshot(104, s))      # a listed subtransaction
        self.assertFalse(xid_in_mvcc_snapshot(105, s))     # between, not listed

    def test_overflowed_snapshot_asks_subtrans(self):
        s = Snapshot(100, 110, (103,), (), True)
        parent = {108: 105, 105: 103, 109: 90}
        top = lambda x: parent.get(x, x) if x not in parent else top(parent[x])
        self.assertTrue(xid_in_mvcc_snapshot(108, s, top))     # 108 -> 105 -> 103
        self.assertFalse(xid_in_mvcc_snapshot(109, s, top))    # its top is before xmin

    def test_precedes_wraps(self):
        self.assertTrue(xid_precedes(100, 200))
        self.assertTrue(xid_precedes(0xFFFFFF00, 5))           # 5 is "after" past wraparound
        self.assertFalse(xid_precedes(5, 0xFFFFFF00))
        self.assertTrue(xid_precedes(2, 3))                    # special xids: plain order

    def test_own_xid_counts_for_xmin_not_xip(self):
        procs, gen, sub, B = world()
        a, b = B("a"), B("b")
        a.begin()
        a.run("write")                                          # 1000
        b.run("write")                                          # 1001, committed
        snap = a.run("read")
        self.assertEqual(snap.text(), "1000:1002:")
        self.assertEqual(B("c").run("read").text(), "1000:1002:1000")

    def test_own_xid_at_xmax(self):
        """A's snapshot had it read right after B's insert, in the
        recording's step 02 (lesson 11's first exercise)."""
        procs, gen, sub, B = world(664)
        a, b = B("A"), B("B")
        a.begin()
        b.begin()
        self.assertEqual((a.run("write")[1], b.run("write")[1]), (664, 665))
        self.assertEqual(a.run("read").text(), "664:664:")

    def test_running_xids_past_xmax_are_not_listed(self):
        procs, gen, sub, B = world()
        a, b = B("a"), B("b")
        for x in (a, b):
            x.begin()
            x.run("write")
        self.assertEqual(B("c").run("read").text(), "1000:1000:")
        a.commit()                       # the older one: latestCompletedXid 1000
        self.assertEqual(B("d").run("read").text(), "1001:1001:")

    def test_isolation_levels(self):
        procs, gen, sub, B = world()
        rc, rr, w = B("rc"), B("rr"), B("w")
        rc.begin(READ_COMMITTED)
        rr.begin(REPEATABLE_READ)
        first = rr.run("read")
        rc.run("read")
        w.run("write")
        self.assertEqual(rr.run("read"), first)
        self.assertNotEqual(rc.run("read"), first)
        self.assertEqual((rc.proc.xmin, rr.proc.xmin), (0, first.xmin))

    def test_subxid_cache_overflows(self):
        procs, gen, sub, B = world()
        p = B("p")
        p.begin()
        p.run("write")
        for i in range(PGPROC_MAX_CACHED_SUBXIDS + 1):
            p.savepoint("s")
            p.write()
            p.release("s")
        self.assertEqual((len(p.proc.subxids), p.proc.overflowed), (64, True))
        B("w").run("write")
        snap = B("r").run("read")
        self.assertTrue(snap.suboverflowed)
        last = p.live[-1]
        self.assertTrue(xid_in_mvcc_snapshot(last, snap, lambda x: sub.topmost(x, snap.xmin)))

    def test_rollback_to_drops_the_subxid(self):
        procs, gen, sub, B = world()
        p = B("p")
        p.begin()
        p.run("write")                                         # 1000
        p.savepoint("s")
        p.write()                                              # 1001
        self.assertEqual(p.proc.subxids, [1001])
        p.rollback_to("s")
        self.assertEqual((p.proc.subxids, procs.latest_completed), ([], 1001))
        self.assertFalse(p.is_current(1001))


if __name__ == "__main__":
    unittest.main()
