"""Unit tests for tinypg.prune on pages built by hand: the chain rules
the recording doesn't reach, PageRepairFragmentation()'s two copying
paths, the horizon's bounds, and heap_hot_search_buffer()'s stops."""

import unittest

from tinypg.clog import ABORTED, COMMITTED, IN_PROGRESS
from tinypg.heaptuple import form_tuple
from tinypg.page import (BLCKSZ, LP_DEAD, LP_NORMAL, LP_REDIRECT, LP_UNUSED, PD_ALL_VISIBLE,
                         PD_HAS_FREE_LINES, PD_PAGE_FULL, Page, maxalign)
from tinypg.prune import (DEAD, DELETE_IN_PROGRESS, LIVE, RECENTLY_DEAD, Horizons,
                          hot_search, plan_prune, prune_and_freeze, prune_opt,
                          repair_fragmentation)
from tinypg.snapshot import Proc
from tinypg.versions import heap_delete, heap_update
from tinypg.visibility import Reader

DESC = ["int4", "int4"]
STATUS = {100: COMMITTED, 101: COMMITTED, 102: COMMITTED, 103: ABORTED, 104: IN_PROGRESS}


def page_with(*rows, xid=100):
    page = Page()
    for r in rows:
        off = page.add_item(bytes(form_tuple(r, DESC, xmin=xid)))
        lp = page.item_id(off)
        page.data[lp.off + 12:lp.off + 18] = bytes([0, 0, 0, 0, off, 0])
    return page


def update(page, off, row, xid):
    return heap_update(page, 0, off, form_tuple(row, DESC, xmin=0), xid)


def world(latest=103, running=()):
    """A proc array where latest is the newest finished xid and the xids in
    running are still running; returns it, the pruning backend's proc and
    a reader with a fresh snapshot."""
    procs = Horizons(latest, 3)
    for x in running:
        procs.add(Proc(f"p{x}")).xid = x
    me = procs.add(Proc("me"))
    snap = procs.get_snapshot_data(me)
    return procs, me, Reader(snap, lambda x: False, lambda x: STATUS.get(x, IN_PROGRESS))


class ChainTest(unittest.TestCase):
    def test_whole_chain_dead_root_becomes_lp_dead(self):
        page = page_with([1, 1])
        new = update(page, 1, [1, 2], 101)
        heap_delete(page, 0, new, 102)
        procs, me, reader = world()
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual((plan.dead, plan.unused, plan.redirected), ([1], [2], []))
        self.assertEqual(plan.htsv, {1: DEAD, 2: DEAD})
        self.assertEqual(plan.conflict_xid, 102)
        self.assertEqual(page.max_offset(), 1)          # lp 2 truncated
        self.assertEqual(page.header().upper, BLCKSZ)   # nothing left with storage

    def test_live_end_of_chain_gets_a_redirect(self):
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        b = update(page, a, [1, 3], 102)
        procs, me, reader = world()
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual((plan.redirected, plan.unused), ([(1, b)], [a]))
        self.assertEqual(page.item_id(1), (b, LP_REDIRECT, 0))
        self.assertEqual(page.item_id(a).flags, LP_UNUSED)
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)

    def test_an_older_snapshot_keeps_versions(self):
        """Another backend holds a snapshot taken while 102 was running
        (xmin 102): the version 102 replaced is one it may still see, so it
        stays, RECENTLY_DEAD, and the page's next pd_prune_xid is 102."""
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        b = update(page, a, [1, 3], 102)
        procs, me, reader = world()
        procs.add(Proc("other")).xmin = 102
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual((plan.htsv[1], plan.htsv[a], plan.htsv[b]), (DEAD, RECENTLY_DEAD, LIVE))
        self.assertEqual((plan.redirected, plan.unused), ([(1, a)], []))
        self.assertEqual(page.header().prune_xid, 102)

    def test_recently_dead_before_dead_goes_too(self):
        """A RECENTLY_DEAD member before a DEAD one goes with the chain's
        dead part. Here lp 1's deleter 101 counts as recent only because
        the test says so, while lp 2's deleter 102 is old."""
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        b = update(page, a, [1, 3], 102)
        procs, me, reader = world()
        orig = procs.is_removable
        procs.is_removable = lambda m, x, allow_update=True: (x != 101, False)
        plan = plan_prune(page, reader, procs, me)
        procs.is_removable = orig
        self.assertEqual(plan.htsv[1], RECENTLY_DEAD)
        self.assertEqual((plan.redirected, plan.unused), ([(1, b)], [a]))

    def test_aborted_heap_only_tuple_is_unused(self):
        page = page_with([1, 1])
        bad = update(page, 1, [1, 9], 103)               # 103 aborted
        procs, me, reader = world()
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual((plan.unused, plan.redirected, plan.dead), ([bad], [], []))
        self.assertEqual(plan.htsv[1], LIVE)            # its xmax is invalid now
        self.assertEqual(plan.conflict_xid, 0)          # an aborted insert hides nothing

    def test_delete_in_progress(self):
        page = page_with([1, 1])
        heap_delete(page, 0, 1, 104)
        procs, me, reader = world(running=(104,))
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual(plan.htsv[1], DELETE_IN_PROGRESS)
        self.assertEqual(plan.new_prune_xid, 104)
        self.assertFalse(plan.do_prune)

    def test_redirect_to_nothing_becomes_dead(self):
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        procs, me, reader = world()
        prune_and_freeze(page, reader, procs, me)       # 1 -> a
        heap_delete(page, 0, a, 102)
        plan = prune_and_freeze(page, reader, procs, me)
        self.assertEqual((plan.dead, plan.unused), ([1], [a]))

    def test_all_visible_on_a_read(self):
        page = page_with([1, 1], [2, 2])
        page.set_header(prune_xid=100)
        procs, me, reader = world()
        plan = prune_and_freeze(page, reader, procs, me, set_vm=True)
        self.assertTrue(plan.do_set_vm)
        self.assertTrue(page.header().flags & PD_ALL_VISIBLE)
        self.assertEqual((page.header().prune_xid, plan.conflict_xid), (0, 100))


class PruneOptTest(unittest.TestCase):
    def test_page_full_prunes_a_roomy_page(self):
        """PD_PAGE_FULL (an UPDATE found no room) makes a read prune even
        with plenty of space, and the prune clears it."""
        page = page_with([1, 1])
        update(page, 1, [1, 2], 101)
        procs, me, reader = world()
        self.assertIsNone(prune_opt(page, reader, procs, me).plan)
        page.set_header(flags=page.header().flags | PD_PAGE_FULL)
        d = prune_opt(page, reader, procs, me)
        self.assertEqual(d.plan.redirected, [(1, 2)])
        self.assertFalse(page.header().flags & PD_PAGE_FULL)

    def test_reasons_not_to_prune(self):
        page = page_with([1, 1])
        procs, me, reader = world()
        self.assertEqual(prune_opt(page, reader, procs, me).why, "no prune_xid")
        update(page, 1, [1, 2], 101)
        self.assertEqual(prune_opt(page, reader, procs, me).why,
                         f"free space {page.heap_free_space()} >= 819")

    def test_fillfactor_raises_the_threshold(self):
        page = page_with(*[[i, i] for i in range(130)])
        update(page, 1, [0, 1], 101)
        procs, me, reader = world()
        room = page.heap_free_space()
        self.assertTrue(819 < room < 4096)
        self.assertIsNone(prune_opt(page, reader, procs, me).plan)
        self.assertEqual(prune_opt(page, reader, procs, me, fillfactor=50).plan.redirected,
                         [(1, 131)])

    def test_horizon_recomputed_only_when_xmin_moves(self):
        """The case the recording shows: a backend recomputes its horizon
        only once its newest snapshot's xmin has moved since the last time."""
        procs, me, _ = world()
        other = procs.add(Proc("other"))
        other.xmin = 101                                    # holds a snapshot
        self.assertEqual(procs.is_removable(me, 101), (False, True))
        self.assertEqual(procs.vis_of(me).maybe_needed, 101)
        other.xmin = 0                                      # its transaction ends
        self.assertEqual(procs.is_removable(me, 101), (False, False))
        me.xmin = 0
        procs.get_snapshot_data(me)                         # same xmin, 104
        self.assertEqual(procs.is_removable(me, 101), (False, False))
        procs.latest_completed = 105                        # 104 and 105 finish
        me.xmin = 0
        procs.get_snapshot_data(me)                         # xmin 106
        self.assertEqual(procs.is_removable(me, 101), (True, True))


class RepairFragmentationTest(unittest.TestCase):
    def test_presorted_moves_and_leaves_the_gap(self):
        page = page_with([1, 1], [2, 2], [3, 3])
        lp2 = page.item_id(2)
        page.data[24 + 4:24 + 8] = bytes(4)             # lp 2 unused
        repair_fragmentation(page)
        size = maxalign(lp2.len)
        self.assertEqual(page.item_id(3).off, BLCKSZ - 2 * size)
        self.assertEqual(page.header().upper, BLCKSZ - 2 * size)
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)
        # lp 3 now sits where lp 2 was; its old place, below the new
        # pd_upper, still holds a copy of it: free space is not zeroed
        self.assertEqual(bytes(page.data[BLCKSZ - 2 * size:BLCKSZ - 2 * size + lp2.len]),
                         page.get_item(3))
        self.assertEqual(bytes(page.data[BLCKSZ - 3 * size:BLCKSZ - 3 * size + 8]),
                         page.get_item(3)[:8])

    def test_trailing_unused_truncated(self):
        page = page_with([1, 1], [2, 2], [3, 3])
        page.data[24 + 8:24 + 12] = bytes(4)            # lp 3 unused
        repair_fragmentation(page)
        self.assertEqual(page.max_offset(), 2)
        self.assertFalse(page.header().flags & PD_HAS_FREE_LINES)

    def test_not_presorted_packs_in_line_pointer_order(self):
        """Line pointer 1 reused, so its tuple is the lowest on the page:
        not presorted. With 3 or 12 tuples kept, the copy is of the page
        from pd_upper down; with 2 kept of 12 line pointers (fewer than a
        quarter), of only those tuples."""
        for n, drop in ((3, [2]), (12, [2]), (12, list(range(2, 12)))):
            page = page_with(*[[i, i] for i in range(n)])
            page.data[24:28] = bytes(4)                 # lp 1 unused
            page.set_header(flags=PD_HAS_FREE_LINES)
            page.add_item(bytes(form_tuple([99, 99], DESC, xmin=100)))   # into lp 1, lowest
            for off in drop:
                page.data[24 + 4 * (off - 1):24 + 4 * off] = bytes(4)    # unused
            items = {off: page.get_item(off) for off in range(1, page.max_offset() + 1)
                     if page.item_id(off).flags == LP_NORMAL}
            repair_fragmentation(page)
            at = BLCKSZ
            for off, item in items.items():
                at -= maxalign(len(item))
                self.assertEqual(page.item_id(off).off, at)
                self.assertEqual(page.get_item(off), item)
            self.assertEqual(page.header().upper, at)


class HotSearchTest(unittest.TestCase):
    def test_follows_chain_and_redirect(self):
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        b = update(page, a, [1, 3], 102)
        self.assertEqual(hot_search(page, 1, lambda off: off == b), (b, [1, a, b]))
        procs, me, reader = world()
        prune_and_freeze(page, reader, procs, me)
        self.assertEqual(hot_search(page, 1, lambda off: True), (b, [1, b]))

    def test_heap_only_tuple_cannot_start(self):
        page = page_with([1, 1])
        a = update(page, 1, [1, 2], 101)
        self.assertEqual(hot_search(page, a, lambda off: True), (None, []))

    def test_dead_line_pointer_stops(self):
        page = page_with([1, 1])
        page.data[24:28] = (0 | LP_DEAD << 15).to_bytes(4, "little")
        self.assertEqual(hot_search(page, 1, lambda off: True), (None, []))


if __name__ == "__main__":
    unittest.main()
