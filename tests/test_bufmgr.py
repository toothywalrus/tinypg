"""Lesson 5: the buffer pool on its own: the state word, pins, the usage
count, the clock sweep, content locks, and a table read and written
through the pool."""

import os
import tempfile
import unittest

from tinypg import bufmgr
from tinypg.bufmgr import (EXCLUSIVE, MAIN_FORKNUM, SHARE, SHARE_EXCLUSIVE, Backend,
                           NoUnpinnedBuffers, RelFileLocator, SharedBuffers, WouldWait,
                           refcount, usagecount)
from tinypg.heapfile import HeapFile
from tinypg.page import BLCKSZ

REL = RelFileLocator(1663, 5, 16384)


class Blank:
    """A storage manager with any number of empty pages, counting writes."""
    def __init__(self):
        self.writes = []

    def read(self, tag):
        return bytes(BLCKSZ)

    def write(self, tag, data):
        self.writes.append(tag.block)


def pool(n):
    return SharedBuffers(n, Blank())


class StateWordTest(unittest.TestCase):
    def test_layout_matches_buf_internals_h(self):
        # 18 bits refcount, 4 usage, 12 flags, then the lock: 18 bits of
        # share count, one share-exclusive bit, one exclusive bit
        self.assertEqual(bufmgr.BUF_USAGECOUNT_ONE, 1 << 18)
        self.assertEqual(bufmgr.BM_DIRTY, 1 << 23)
        self.assertEqual(bufmgr.BM_PERMANENT, 1 << 31)
        self.assertEqual(bufmgr.BM_LOCK_VAL_SHARED, 1 << 34)
        self.assertEqual(bufmgr.BM_LOCK_VAL_EXCLUSIVE, 1 << 53)
        self.assertLess(bufmgr.BM_LOCK_VAL_EXCLUSIVE, 1 << 64)


class PinTest(unittest.TestCase):
    def test_hits_raise_usage_to_five(self):
        p = pool(4)
        b = Backend(p)
        buf = b.read_buffer(REL, MAIN_FORKNUM, 0)
        b.release(buf)
        seen = [usagecount(p.descs[buf].state)]
        for _ in range(6):
            b.release(b.read_buffer(REL, MAIN_FORKNUM, 0))
            seen.append(usagecount(p.descs[buf].state))
        self.assertEqual(seen, [1, 2, 3, 4, 5, 5, 5])
        self.assertEqual(p.stats["read"], 1)
        self.assertEqual(p.stats["hit"], 6)

    def test_a_backend_counts_once(self):
        """Pinning twice from one backend: refcount 1, one use."""
        p = pool(4)
        a, b = Backend(p), Backend(p)
        buf = a.read_buffer(REL, MAIN_FORKNUM, 0)
        a.read_buffer(REL, MAIN_FORKNUM, 0)
        self.assertEqual(refcount(p.descs[buf].state), 1)
        self.assertEqual(usagecount(p.descs[buf].state), 1)
        b.read_buffer(REL, MAIN_FORKNUM, 0)
        self.assertEqual(refcount(p.descs[buf].state), 2)
        self.assertEqual(usagecount(p.descs[buf].state), 2)
        a.release(buf)
        a.release(buf)
        b.release(buf)
        self.assertEqual(refcount(p.descs[buf].state), 0)


class ClockSweepTest(unittest.TestCase):
    def test_empty_pool_fills_in_order(self):
        p = pool(4)
        b = Backend(p)
        got = []
        for blk in range(4):
            buf = b.read_buffer(REL, MAIN_FORKNUM, blk)
            b.release(buf)
            got.append(buf)
        self.assertEqual(got, [0, 1, 2, 3])
        self.assertEqual(p.next_victim, 0)

    def test_sweep_lowers_and_skips_pinned(self):
        p = pool(4)
        b = Backend(p)
        for blk in range(4):
            b.release(b.read_buffer(REL, MAIN_FORKNUM, blk))
        held = b.read_buffer(REL, MAIN_FORKNUM, 1)          # pinned, usage 2
        p.trace = []
        buf = b.read_buffer(REL, MAIN_FORKNUM, 9)
        # first pass: 0 lowered, 1 pinned, 2 and 3 lowered; then 0 is free
        self.assertEqual(p.trace, [("decrement", 0), ("pinned", 1), ("decrement", 2),
                                   ("decrement", 3), ("victim", 0)])
        self.assertEqual(buf, 0)
        self.assertEqual(usagecount(p.descs[held].state), 2)
        b.release(buf)
        b.release(held)

    def test_at_most_six_passes(self):
        """BM_MAX_USAGE_COUNT + 1 complete cycles: with every buffer at 5,
        the victim is found after 5 * NBuffers + 1 ticks."""
        p = pool(16)
        b = Backend(p)
        for blk in range(16):
            for _ in range(5):
                b.release(b.read_buffer(REL, MAIN_FORKNUM, blk))
        p.trace = []
        b.release(b.read_buffer(REL, MAIN_FORKNUM, 99))
        self.assertEqual(len(p.trace), 5 * 16 + 1)

    def test_every_buffer_pinned(self):
        p = pool(3)
        b = Backend(p)
        for blk in range(3):
            b.read_buffer(REL, MAIN_FORKNUM, blk)
        with self.assertRaises(NoUnpinnedBuffers):
            b.read_buffer(REL, MAIN_FORKNUM, 3)

    def test_dirty_victim_is_written_first(self):
        p = pool(2)
        b = Backend(p)
        buf = b.read_buffer(REL, MAIN_FORKNUM, 0)
        b.lock(buf, EXCLUSIVE)
        b.mark_dirty(buf)
        b.unlock_release(buf)
        b.release(b.read_buffer(REL, MAIN_FORKNUM, 1))
        b.release(b.read_buffer(REL, MAIN_FORKNUM, 2))
        self.assertEqual(p.smgr.writes, [0])
        self.assertEqual(p.stats["written"], 1)
        self.assertEqual(p.stats["evicted"], 1)


class ContentLockTest(unittest.TestCase):
    def setUp(self):
        self.p = pool(2)
        self.a, self.b = Backend(self.p), Backend(self.p)
        self.buf = self.a.read_buffer(REL, MAIN_FORKNUM, 0)
        self.b.read_buffer(REL, MAIN_FORKNUM, 0)

    def conflicts(self, held, wanted):
        self.a.lock(self.buf, held)
        try:
            self.b.lock(self.buf, wanted)
        except WouldWait:
            return True
        finally:
            self.a.unlock(self.buf)
        self.b.unlock(self.buf)
        return False

    def test_conflict_table(self):
        modes = (SHARE, SHARE_EXCLUSIVE, EXCLUSIVE)
        table = {(h, w): self.conflicts(h, w) for h in modes for w in modes}
        self.assertEqual(table, {
            (SHARE, SHARE): False, (SHARE, SHARE_EXCLUSIVE): False, (SHARE, EXCLUSIVE): True,
            (SHARE_EXCLUSIVE, SHARE): False, (SHARE_EXCLUSIVE, SHARE_EXCLUSIVE): True,
            (SHARE_EXCLUSIVE, EXCLUSIVE): True,
            (EXCLUSIVE, SHARE): True, (EXCLUSIVE, SHARE_EXCLUSIVE): True,
            (EXCLUSIVE, EXCLUSIVE): True})

    def test_mark_dirty_needs_exclusive(self):
        self.a.lock(self.buf, SHARE)
        with self.assertRaises(AssertionError):
            self.a.mark_dirty(self.buf)

    def test_lock_needs_pin(self):
        c = Backend(self.p)
        with self.assertRaises(AssertionError):
            c.lock(self.buf, SHARE)


class HeapThroughPoolTest(unittest.TestCase):
    def test_same_pages_as_direct_io(self):
        """Inserting through a pool of 3 buffers (so pages are evicted and
        read back) leaves the same file as writing pages directly."""
        rows = [[i, "x" * 300] for i in range(200)]
        with tempfile.TemporaryDirectory() as d:
            direct = HeapFile(os.path.join(d, "a"), ["int", "text"])
            p = SharedBuffers(3)
            pooled = HeapFile(os.path.join(d, "b"), ["int", "text"], pool=p)
            for row in rows:
                self.assertEqual(direct.insert(row, xid=700), pooled.insert(row, xid=700))
            self.assertGreater(p.stats["evicted"], 0)
            pooled.backend.flush_all()
            self.assertFalse(pooled.backend.private)
            with open(direct.path, "rb") as f, open(pooled.path, "rb") as g:
                self.assertEqual(f.read(), g.read())


if __name__ == "__main__":
    unittest.main()
