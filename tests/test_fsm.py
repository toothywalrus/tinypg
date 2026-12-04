"""Lesson 4: the free space map, page by page and as a tree of pages."""

import os
import tempfile
import unittest

from tinypg import fsm
from tinypg.heapfile import HeapFile
from tinypg.page import PD_HAS_FREE_LINES, Page, pack_item_id, ITEM_ID, LP_UNUSED


class CategoryTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((fsm.NODES_PER_PAGE, fsm.NON_LEAF_NODES_PER_PAGE,
                          fsm.LEAF_NODES_PER_PAGE, fsm.FSM_TREE_DEPTH), (8164, 4095, 4069, 3))

    def test_categories(self):
        self.assertEqual([fsm.avail_to_cat(n) for n in (0, 31, 32, 140, 8159, 8160)],
                         [0, 0, 1, 4, 254, 255])
        self.assertEqual([fsm.needed_to_cat(n) for n in (0, 1, 32, 33, 232)], [1, 1, 1, 2, 8])

    def test_page_order(self):
        # depth first: root, middle page 0, bottom pages 0..4068, middle page 1, ...
        addrs = [(2, 0), (1, 0), (0, 0), (0, 1), (0, 4068), (1, 1), (0, 4069)]
        self.assertEqual([fsm.logical_to_physical(a) for a in addrs],
                         [0, 1, 2, 3, 4070, 4071, 4072])


class FSMPageTest(unittest.TestCase):
    def page(self, leaves):
        fp = fsm.FSMPage(Page())
        for slot, v in enumerate(leaves):
            fp.set_avail(slot, v)
        return fp

    def test_bubble_up(self):
        fp = self.page([4, 5, 5, 7, 2, 6, 5, 2])
        self.assertEqual(fp.max_avail(), 7)
        self.assertEqual(fp.node(fsm.parentof(fsm.NON_LEAF_NODES_PER_PAGE + 4)), 6)
        self.assertFalse(fp.set_avail(3, 7))          # unchanged: nothing to do

    def test_search_moves_on(self):
        fp = self.page([0, 0, 9, 0, 0, 9, 0, 9])
        self.assertEqual([fp.search_avail(8, True) for _ in range(5)], [2, 5, 7, 2, 5])
        self.assertEqual(fp.next_slot, 6)
        self.assertEqual(fp.search_avail(10, True), -1)

    def test_upper_level_keeps_slot(self):
        fp = self.page([0, 9])
        self.assertEqual(fp.search_avail(8, False), 1)
        self.assertEqual(fp.next_slot, 1)


class HeapFsmTest(unittest.TestCase):
    def test_full_page_is_recorded(self):
        with tempfile.TemporaryDirectory() as d:
            t = HeapFile(os.path.join(d, "t"), ["int", "text"])
            t.new_session()
            for i in range(35):                       # 34 rows of 232 bytes fill a page
                tid = t.insert([i, "x" * 200], xid=5)
            self.assertEqual(tid, (1, 1))
            self.assertEqual(t.fsm.nblocks(), 3)
            self.assertEqual(t.fsm.peek(2).get_avail(0), 4)          # 140 bytes left
            self.assertEqual(t.fsm.peek(1).page.data, bytes(8192))   # never read
            t.new_session()                           # map knows nothing with room:
            self.assertEqual(t.insert([99, "y"], xid=6), (1, 2))     # the last page

    def test_reuses_unused_line_pointer(self):
        p = Page()
        for _ in range(3):
            p.add_item(b"x" * 24)
        ITEM_ID.pack_into(p.data, 24 + 4, pack_item_id(0, LP_UNUSED, 0))   # free lp 2
        p.set_header(flags=PD_HAS_FREE_LINES)
        self.assertEqual(p.add_item(b"y" * 24), 2)
        self.assertEqual(p.add_item(b"z" * 24), 4)
        self.assertEqual(p.header().flags & PD_HAS_FREE_LINES, 0)  # the hint was cleared


if __name__ == "__main__":
    unittest.main()
