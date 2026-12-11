"""B-tree pages (lesson 17): index tuples and pivots, suffix truncation,
the special space and metapage, CREATE INDEX's build, and searches that
move right."""

import unittest

from tinypg.btree import (BTP_LEAF, BTP_META, BTP_ROOT, P_HIKEY, P_NONE, binsrch, build,
                          compare, downlink, form_tuple, get_meta, heap_tid, init_metapage,
                          is_pivot, items, key_of, minus_infinity, natts, opaque, search,
                          set_downlink, truncate, tuple_size)
from tinypg.page import Page


def keys_on(page):
    return [key_of(t) for t in items(page)]


class TupleTest(unittest.TestCase):
    def test_plain_tuple(self):
        t = form_tuple(734, (1, 141))
        self.assertEqual(len(t), 16)
        self.assertEqual(tuple_size(t), 16)
        self.assertEqual(t[8:12], bytes.fromhex("de020000"))
        self.assertFalse(is_pivot(t))
        self.assertEqual(heap_tid(t), (1, 141))

    def test_truncated_high_key_keeps_the_key_only(self):
        hikey = truncate(form_tuple(732, (1, 140)), form_tuple(734, (1, 141)))
        self.assertTrue(is_pivot(hikey))
        self.assertEqual((natts(hikey), key_of(hikey), heap_tid(hikey)), (1, 734, None))
        self.assertEqual(len(hikey), 16)
        self.assertEqual(downlink(hikey), 1)       # the heap block, left in t_tid

    def test_equal_keys_need_a_heap_tid(self):
        hikey = truncate(form_tuple(7, (0, 5)), form_tuple(7, (0, 6)))
        self.assertEqual(len(hikey), 24)
        self.assertEqual((key_of(hikey), heap_tid(hikey)), (7, (0, 5)))

    def test_minus_infinity(self):
        t = minus_infinity(set_downlink(truncate(form_tuple(1, (0, 1)), form_tuple(2, (0, 2))), 9))
        self.assertEqual((len(t), natts(t), key_of(t), downlink(t)), (8, 0, None, 9))


class MetapageTest(unittest.TestCase):
    def test_layout(self):
        page = Page()
        init_metapage(page, 3, 1)
        self.assertEqual(page.header().lower, 72)
        self.assertEqual(page.data[24:72].hex(), "6231050004000000030000000100000003000000"
                         "010000000000000000000000000000000000f0bf0100000000000000")
        self.assertEqual(opaque(page).flags, BTP_META)
        self.assertEqual(get_meta(page).fastroot, 3)


class BuildTest(unittest.TestCase):
    def setUp(self):
        self.order = []
        self.pages = build([(2 * i, (i // 100, i % 100 + 1)) for i in range(1, 1001)],
                           on_page=lambda b, level: self.order.append(b))

    def test_shape(self):
        meta = get_meta(self.pages[0])
        self.assertEqual((meta.root, meta.level), (3, 1))
        self.assertEqual(self.order, [1, 2, 4, 3])
        root = self.pages[3]
        self.assertEqual(opaque(root).flags, BTP_ROOT)
        self.assertEqual(keys_on(root), [None, 734, 1466])
        self.assertEqual([downlink(t) for t in items(root)], [1, 2, 4])

    def test_leaves_link_and_bound(self):
        blocks, blkno = [], 1
        while blkno != P_NONE:
            blocks.append(blkno)
            o = opaque(self.pages[blkno])
            self.assertEqual(o.flags, BTP_LEAF)
            blkno = o.next
        self.assertEqual(blocks, [1, 2, 4])
        one = self.pages[1]
        self.assertEqual(keys_on(one)[:3], [734, 2, 4])     # the high key comes first
        self.assertEqual(keys_on(self.pages[4])[0], 1466)    # rightmost: no high key
        self.assertEqual(one.free_space(), 808)

    def test_fillfactor(self):
        pages = build([(i, (0, i)) for i in range(1, 101)], fillfactor=10)
        self.assertEqual(opaque(pages[1]).next, 2)
        self.assertEqual(pages[1].max_offset(), 39)          # 38 items and the high key


class SearchTest(unittest.TestCase):
    def setUp(self):
        self.pages = build([(2 * i, (0, i)) for i in range(1, 1001)])

    def test_compare_on_internal_page(self):
        root = self.pages[3]
        self.assertEqual(compare(root, 1, -10**9), 1)        # minus infinity
        self.assertEqual(compare(root, 2, 734), 1)           # = a truncated pivot: go right
        self.assertEqual(compare(root, 2, 733), -1)

    def test_binsrch(self):
        root, probes = self.pages[3], []
        self.assertEqual(binsrch(root, 1000, probes=probes), 2)
        self.assertEqual(binsrch(root, 2, probes=[]), 1)
        self.assertEqual(binsrch(self.pages[1], 4), 3)       # leaf: first item >= key
        self.assertEqual(binsrch(self.pages[1], 5), 4)

    def test_every_key_found(self):
        for i in range(1, 1001):
            blkno, off, stack = search(self.pages.__getitem__, 2 * i)
            self.assertEqual(heap_tid(self.pages[blkno].get_item(off)), (0, i))
            self.assertEqual(len(stack), 1)

    def test_move_right(self):
        """A leaf split after the root was read: half of block 1's keys are
        now on a new block 5, which the stale root does not point at."""
        old = self.pages[1]
        left, right = Page(bytes(old.data)), Page(bytes(old.data))
        pages = dict(self.pages)
        pages[1], pages[5] = left, right
        from tinypg.btree import set_opaque, tuple_overwrite
        tuple_overwrite(left, P_HIKEY, truncate(form_tuple(398, (0, 199)),
                                                form_tuple(400, (0, 200))))
        set_opaque(left, next=5)
        set_opaque(right, prev=1, next=2)
        steps = []
        blkno, off, _ = search(pages.__getitem__, 500, steps=steps)
        self.assertEqual([(s.blkno, s.action) for s in steps],
                         [(3, "descend"), (1, "moveright"), (5, "leaf")])
        self.assertEqual(blkno, 5)


if __name__ == "__main__":
    unittest.main()
