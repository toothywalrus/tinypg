"""Unit tests for tinypg.vacuum on pages built by hand: a table without
indexes, the OldestXmin cutoff, LP_DEAD line pointers an earlier prune
left, PageTruncateLinePointerArray(), the bypass threshold, the bulk
delete's TID test and the all-visible decision."""

import unittest

from tinypg.clog import COMMITTED, IN_PROGRESS
from tinypg.heaptuple import form_tuple
from tinypg.page import (LP_DEAD, LP_NORMAL, LP_UNUSED, PD_ALL_VISIBLE, PD_HAS_FREE_LINES,
                         Page)
from tinypg.prune import Horizons, _set_item_id, prune_and_freeze
from tinypg.snapshot import Proc
from tinypg.vacuum import (Index, VacuumVis, bulk_delete, bypass_index_vacuuming,
                           heap_vacuum_rel, page_truncate_line_pointer_array,
                           would_be_all_visible)
from tinypg.versions import heap_delete
from tinypg.visibility import Reader

DESC = ["int4", "int4"]
STATUS = {100: COMMITTED, 101: COMMITTED, 102: COMMITTED}


def page_with(n, xid=100):
    page = Page()
    for i in range(1, n + 1):
        off = page.add_item(bytes(form_tuple([i, i], DESC, xmin=xid)))
        lp = page.item_id(off)
        page.data[lp.off + 12:lp.off + 18] = bytes([0, 0, 0, 0, off, 0])
    return page


def index_of(n):
    return Index("i", [((0, off), off) for off in range(1, n + 1)])


def reader():
    return Reader(None, lambda x: False, lambda x: STATUS.get(x, IN_PROGRESS))


def vis(oldest_xmin, latest=102):
    return VacuumVis(Horizons(latest, 3), oldest_xmin)


class PhasesTest(unittest.TestCase):
    def test_three_phases_with_an_index(self):
        page = page_with(5)
        heap_delete(page, 0, 2, 101)
        heap_delete(page, 0, 4, 101)
        report, (after,) = heap_vacuum_rel([page], [index_of(5)], reader(), vis(103))
        (_, plan), = report.passes
        self.assertEqual(plan.dead, [2, 4])                  # phase I: LP_DEAD
        self.assertEqual(report.index_deleted, {"i": [2, 4]})
        self.assertEqual([t for t, _ in after.entries], [(0, 1), (0, 3), (0, 5)])
        self.assertEqual([page.item_id(n).flags for n in (2, 4)], [LP_UNUSED, LP_UNUSED])
        self.assertEqual(report.num_index_scans, 1)
        self.assertEqual((report.tuples_deleted, report.live_tuples), (2, 3))
        self.assertTrue(page.header().flags & PD_ALL_VISIBLE)
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)

    def test_no_index_marks_unused_in_the_first_pass(self):
        page = page_with(3)
        heap_delete(page, 0, 3, 101)
        report, indexes = heap_vacuum_rel([page], [], reader(), vis(103))
        (_, plan), = report.passes
        self.assertEqual((plan.dead, plan.unused), ([], [3]))
        self.assertEqual(page.max_offset(), 2)               # truncated by the prune
        self.assertEqual(report.num_index_scans, 0)
        self.assertEqual(report.cleanup, [])
        self.assertEqual(report.lines()[-1].split(":")[0], "index scan not needed")

    def test_deleter_not_older_than_oldest_xmin_stays(self):
        page = page_with(3)
        heap_delete(page, 0, 2, 102)
        report, _ = heap_vacuum_rel([page], [index_of(3)], reader(), vis(102))
        self.assertEqual(report.recently_dead_tuples, 1)
        self.assertEqual(report.lpdead_items, 0)
        self.assertEqual(page.item_id(2).flags, LP_NORMAL)
        self.assertFalse(page.header().flags & PD_ALL_VISIBLE)

    def test_lp_dead_left_by_a_read_is_collected_not_counted(self):
        page = page_with(3)
        heap_delete(page, 0, 1, 101)
        procs = Horizons(102, 3)
        me = procs.add(Proc("me"))
        procs.get_snapshot_data(me)
        prune_and_freeze(page, reader(), procs, me)          # a read's prune
        self.assertEqual(page.item_id(1).flags, LP_DEAD)
        report, (after,) = heap_vacuum_rel([page], [index_of(3)], reader(), vis(103))
        self.assertEqual((report.lpdead_items, report.tuples_deleted), (1, 0))
        self.assertEqual(report.index_deleted, {"i": [1]})
        self.assertEqual(page.item_id(1).flags, LP_UNUSED)   # line pointer 1 is kept


class TruncateTest(unittest.TestCase):
    def test_trailing_unused_go_and_hint_follows(self):
        page = page_with(5)
        for off in (2, 4, 5):
            _set_item_id(page, off, 0, LP_UNUSED, 0)
        page_truncate_line_pointer_array(page)
        self.assertEqual(page.max_offset(), 3)
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)
        _set_item_id(page, 2, page.item_id(1).off, LP_NORMAL, page.item_id(1).len)
        page_truncate_line_pointer_array(page)
        self.assertFalse(page.header().flags & PD_HAS_FREE_LINES)

    def test_line_pointer_one_stays(self):
        page = page_with(2)
        _set_item_id(page, 2, 0, LP_UNUSED, 0)
        _set_item_id(page, 1, 0, LP_UNUSED, 0)
        page_truncate_line_pointer_array(page)
        self.assertEqual(page.max_offset(), 1)
        self.assertTrue(page.header().flags & PD_HAS_FREE_LINES)   # lp 1 is free


class BypassTest(unittest.TestCase):
    def test_threshold_is_two_percent_rounded_down(self):
        self.assertFalse(bypass_index_vacuuming(59, 1))      # int(1.18) = 1
        self.assertFalse(bypass_index_vacuuming(99, 1))
        self.assertTrue(bypass_index_vacuuming(100, 1))
        self.assertFalse(bypass_index_vacuuming(100, 2))

    def test_bypass_leaves_lp_dead(self):
        pages = [page_with(2) for _ in range(100)]
        heap_delete(pages[30], 30, 2, 101)
        report, indexes = heap_vacuum_rel(pages, [index_of(2)], reader(), vis(103))
        self.assertFalse(report.do_index_vacuuming)
        self.assertEqual(pages[30].item_id(2).flags, LP_DEAD)
        self.assertEqual(report.new_all_visible_pages, 99)
        self.assertTrue(report.lines()[-1].startswith("index scan bypassed: 1 pages"))

    def test_index_cleanup_on_never_bypasses(self):
        pages = [page_with(2) for _ in range(100)]
        heap_delete(pages[30], 30, 2, 101)
        report, _ = heap_vacuum_rel(pages, [index_of(2)], reader(), vis(103), "on")
        self.assertEqual(pages[30].max_offset(), 1)           # lp 2 unused, truncated


class BulkDeleteTest(unittest.TestCase):
    def test_matches_block_and_offset(self):
        index = Index("i", [((0, 3), 1), ((1, 3), 2), ((0, 4), 3)])
        kept, deleted = bulk_delete(index, {0: [3]})
        self.assertEqual(deleted, [1])
        self.assertEqual([t for t, _ in kept.entries], [(1, 3), (0, 4)])


class AllVisibleTest(unittest.TestCase):
    def test_newest_xmin_must_be_older_than_the_cutoff(self):
        page = page_with(2, xid=102)
        self.assertEqual(would_be_all_visible(page, [], reader(), vis(103)), (True, 102))
        self.assertEqual(would_be_all_visible(page, [], reader(), vis(102))[0], False)

    def test_other_lp_dead_says_no(self):
        page = page_with(2)
        _set_item_id(page, 1, 0, LP_DEAD, 0)
        self.assertEqual(page.item_id(1).flags, LP_DEAD)
        self.assertFalse(would_be_all_visible(page, [], reader(), vis(103))[0])
        self.assertTrue(would_be_all_visible(page, [1], reader(), vis(103))[0])


if __name__ == "__main__":
    unittest.main()
