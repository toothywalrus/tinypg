"""Lesson 18: tinypg's B-tree inserts and page splits on their own."""

import random
import unittest

from tinypg.btinsert import Index, doinsert, find_split_loc, pg_qsort
from tinypg.btree import (BTP_INCOMPLETE_SPLIT, BTP_ROOT, P_HIKEY, build, downlink, form_tuple,
                          get_meta, is_leaf, items, key_of, natts, opaque, search)


def tid(i):
    return (i // 200, i % 200 + 1)


def ascending(n, events=None):
    ix = Index(build([]), events)
    for i in range(1, n + 1):
        doinsert(ix, 2 * i, tid(i))
    return ix


class PgQsortTest(unittest.TestCase):
    def test_sorts(self):
        rng = random.Random(18)
        for n in (0, 1, 6, 7, 8, 40, 41, 300):
            a = [rng.randrange(20) for _ in range(n)]
            pg_qsort(a, lambda x, y: (x > y) - (x < y))
            self.assertEqual(a, sorted(a))

    def test_equal_elements_are_not_kept_in_order(self):
        # Keys sort; the tags show where equal keys ended up. Python's sort
        # is stable, pg_qsort() is not.
        rng = random.Random(1)
        a = [(rng.randrange(5), i) for i in range(50)]
        pg_qsort(a, lambda x, y: (x[0] > y[0]) - (x[0] < y[0]))
        self.assertEqual([k for k, _ in a], sorted(k for k, _ in a))
        self.assertNotEqual(a, sorted(a))


class InsertTest(unittest.TestCase):
    def test_first_insert_makes_a_root_leaf(self):
        ix = ascending(1)
        self.assertEqual((ix.meta().root, ix.meta().level), (1, 0))
        o = opaque(ix.read(1))
        self.assertTrue(is_leaf(o) and o.flags & BTP_ROOT)
        self.assertEqual(ix.read(1).max_offset(), 1)

    def test_root_leaf_holds_407(self):
        ix = ascending(407)
        self.assertEqual(ix.nblocks, 2)
        self.assertEqual(ix.read(1).free_space(), 8)

    def test_408th_splits_and_makes_a_new_root(self):
        events = []
        ix = ascending(408, lambda kind, **d: events.append((kind, d)))
        split = [d for kind, d in events if kind == "split"]
        self.assertEqual(len(split), 1)
        self.assertEqual((split[0]["firstrightoff"], split[0]["newitemoff"],
                          split[0]["newitemonleft"]), (367, 408, False))
        meta = ix.meta()
        self.assertEqual((meta.root, meta.level), (3, 1))
        root = ix.read(3)
        self.assertEqual([(key_of(t), downlink(t)) for t in items(root)], [(None, 1), (734, 2)])
        left = ix.read(1)
        self.assertFalse(opaque(left).flags & BTP_INCOMPLETE_SPLIT)
        self.assertEqual(key_of(left.get_item(P_HIKEY)), 734)
        self.assertEqual(natts(left.get_item(P_HIKEY)), 1)

    def test_middle_split_balances_free_space(self):
        ix = ascending(3000)
        splits = []
        ix.on_event = lambda kind, **d: splits.append(d) if kind == "split" else None
        k = 3001
        while not splits:
            doinsert(ix, k, tid(10000 + k))
            k += 2
        left, right = ix.read(splits[0]["blkno"]), ix.read(splits[0]["rblkno"])
        self.assertLessEqual(abs(left.free_space() - right.free_space()), 20)
        for key in list(range(2, 6001, 2)) + list(range(3001, k, 2)):
            leaf, off, _ = search(ix.read, key)
            self.assertEqual(key_of(ix.read(leaf).get_item(off)), key)

    def test_internal_split_stores_minus_infinity(self):
        ix = ascending(150000)
        meta = ix.meta()
        self.assertEqual(meta.level, 2)
        root = ix.read(meta.root)
        right = ix.read(downlink(root.get_item(2)))
        first = right.get_item(1)          # rightmost: no high key, item 1 is data
        self.assertEqual((len(first), natts(first)), (8, 0))

    def test_equal_keys_are_deduplicated_before_a_split(self):
        events = []
        ix = Index(build([]), lambda kind, **d: events.append(kind))
        for i in range(1, 409):
            doinsert(ix, i % 4, tid(i))
        self.assertEqual(events.count("dedup"), 1)
        self.assertNotIn("split", events)

    def test_find_split_loc_rightmost_keeps_ninety_percent_left(self):
        ix = ascending(407)
        page = ix.read(1)
        new = form_tuple(816, tid(408))
        self.assertEqual(find_split_loc(page, 408, 16, new), (367, False))


if __name__ == "__main__":
    unittest.main()
