"""Lesson 19: tinypg's posting lists, deduplication and bottom-up
deletion on their own."""

import unittest

from tinypg.btdedup import (BT_MAX_ITEM_SIZE, DeleteOp, Status, dedup_pass, form_posting,
                            index_delete_tuples, page_index_multi_delete,
                            page_index_tuple_delete, swap_posting)
from tinypg.btinsert import Index, doinsert
from tinypg.btree import (build, compare, form_tuple, heap_tid, is_posting, items, key_of,
                          max_heap_tid, posting_tids, search, tuple_size)
from tinypg.page import maxalign


def full_leaf(keys):
    ix = Index(build([]))
    for i, k in enumerate(keys):
        doinsert(ix, k, (i // 100, i % 100 + 1))
    return ix


class PostingTest(unittest.TestCase):
    def test_form_posting(self):
        base = form_tuple(5, (0, 1))
        tids = [(0, 1), (0, 7), (3, 2)]
        t = form_posting(base, tids)
        self.assertTrue(is_posting(t))
        self.assertEqual((key_of(t), posting_tids(t)), (5, tids))
        self.assertEqual((heap_tid(t), max_heap_tid(t)), ((0, 1), (3, 2)))
        self.assertEqual(len(t), tuple_size(t))
        self.assertEqual(len(t), maxalign(16 + 3 * 6))
        self.assertEqual(form_posting(t, [(9, 9)]), form_tuple(5, (9, 9)))

    def test_maxpostingsize(self):
        self.assertEqual(BT_MAX_ITEM_SIZE, 2704)

    def test_compare_inside_a_posting_list_is_equal(self):
        ix = full_leaf([0] * 407 + [0])
        page = ix.read(1)
        self.assertEqual(posting_tids(page.get_item(1))[-1], (2, 22))     # 222 TIDs
        for tid, result in (((0, 1), 0), ((1, 50), 0), ((2, 22), 0), ((2, 23), 1)):
            self.assertEqual(compare(page, 1, 0, tid), result)

    def test_swap_posting(self):
        t = form_posting(form_tuple(5, (0, 1)), [(0, 1), (0, 3), (0, 5)])
        newitem, nposting = swap_posting(form_tuple(5, (0, 4)), t, 2)
        self.assertEqual(posting_tids(nposting), [(0, 1), (0, 3), (0, 4)])
        self.assertEqual(heap_tid(newitem), (0, 5))
        self.assertEqual(len(nposting), len(t))


class DedupTest(unittest.TestCase):
    def test_nothing_to_merge_leaves_the_page(self):
        ix = full_leaf(range(407))
        before = bytes(ix.read(1).data)
        self.assertEqual(dedup_pass(ix.read(1), form_tuple(500, (9, 1)), 16, False), 0)
        self.assertEqual(bytes(ix.read(1).data), before)

    def test_runs_become_posting_lists_capped_at_a_sixth_of_a_page(self):
        ix = full_leaf([1] * 300 + [2] * 107)
        page = ix.read(1)
        self.assertEqual(dedup_pass(page, form_tuple(3, (9, 1)), 16, False), 3)
        sizes = [len(t) for t in items(page)]
        self.assertEqual(sizes[0], 1352)                    # 222 TIDs, the cap
        self.assertEqual([len(posting_tids(t)) for t in items(page)], [222, 78, 107])

    def test_inserts_after_a_pass_still_find_their_place(self):
        ix = full_leaf([i % 4 for i in range(408)])
        blk, off, _ = search(ix.read, 2, (4, 7))
        self.assertEqual(key_of(ix.read(blk).get_item(off)), 2)


class PageDeleteTest(unittest.TestCase):
    def test_multi_delete_equals_deleting_one_at_a_time_in_content(self):
        for drop in ([5], [3, 9], [2, 3, 4, 50, 51, 200]):
            ix = full_leaf(range(300))
            a = ix.read(1)
            keep = [t for n, t in enumerate(items(a), 1) if n not in drop]
            page_index_multi_delete(a, drop)
            self.assertEqual(items(a), keep)
            h = a.header()
            self.assertEqual(h.upper, 8192 - 16 - 16 * len(keep))

    def test_tuple_delete(self):
        ix = full_leaf(range(10))
        a = ix.read(1)
        page_index_tuple_delete(a, 1)
        self.assertEqual([key_of(t) for t in items(a)], list(range(1, 10)))


class HeapSideTest(unittest.TestCase):
    def op(self, tids, promising):
        st = [Status(i + 1, p, 20) for i, p in enumerate(promising)]
        return DeleteOp([[t, i] for i, t in enumerate(tids)], st, True, 512)

    def test_stops_after_the_block_that_reaches_the_target(self):
        tids = [(4, i) for i in range(1, 31)] + [(0, i) for i in range(1, 11)]
        op = self.op(tids, [True] * 40)
        index_delete_tuples(op, lambda t: True)
        self.assertEqual({t[0] for t, _ in op.deltids}, {4})      # 30 * 20 = 600 >= 512

    def test_gives_up_at_a_block_that_frees_nothing(self):
        tids = [(4, i) for i in range(1, 9)] + [(5, i) for i in range(1, 5)] + [(6, 1)]
        op = self.op(tids, [True] * 13)
        index_delete_tuples(op, lambda t: t[0] != 5)
        self.assertEqual({t[0] for t, _ in op.deltids}, {4})


if __name__ == "__main__":
    unittest.main()
