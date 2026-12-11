"""Unit tests for tinypg.vm: where a heap page's bits are, setting and
clearing them, counting, VACUUM's skipping rules and an index-only scan's
heap fetches."""

import unittest

from tinypg.page import SIZE_OF_PAGE_HEADER
from tinypg.vm import (ALL_FROZEN, ALL_VISIBLE, HEAPBLOCKS_PER_PAGE, MAPSIZE, VALID_BITS,
                       VisibilityMap, heap_fetches, heapblk_to_mapblock, heapblk_to_mapbyte,
                       heapblk_to_offset, replay_records, scan_blocks)


def all_visible(n, frozen=()):
    vm = VisibilityMap()
    for b in range(n):
        vm.set(b, VALID_BITS if b in frozen else ALL_VISIBLE)
    return vm


class LayoutTest(unittest.TestCase):
    def test_sizes(self):
        self.assertEqual(MAPSIZE, 8168)
        self.assertEqual(HEAPBLOCKS_PER_PAGE, 32672)

    def test_addressing(self):
        self.assertEqual((heapblk_to_mapbyte(50), heapblk_to_offset(50)), (12, 4))
        self.assertEqual(heapblk_to_mapblock(32671), 0)
        self.assertEqual(heapblk_to_mapblock(32672), 1)
        self.assertEqual(heapblk_to_mapbyte(32672), 0)

    def test_set_clear_bytes(self):
        vm = VisibilityMap()
        self.assertEqual(vm.get_status(5), 0)
        self.assertEqual(vm.pages, [])                     # reading doesn't extend
        self.assertEqual(vm.set(5, ALL_VISIBLE), 0)
        self.assertEqual(vm.pages[0].data[SIZE_OF_PAGE_HEADER + 1], 0x04)
        self.assertEqual(vm.set(5, VALID_BITS), ALL_VISIBLE)
        self.assertEqual(vm.pages[0].data[SIZE_OF_PAGE_HEADER + 1], 0x0C)
        self.assertTrue(vm.clear(5, ALL_FROZEN))
        self.assertEqual(vm.get_status(5), ALL_VISIBLE)
        self.assertTrue(vm.clear(5))
        self.assertFalse(vm.clear(5))
        self.assertEqual(vm.pages[0].header().lower, SIZE_OF_PAGE_HEADER)

    def test_never_all_frozen_alone(self):
        with self.assertRaises(AssertionError):
            VisibilityMap().set(0, ALL_FROZEN)
        with self.assertRaises(AssertionError):
            all_visible(1, frozen={0}).clear(0, ALL_VISIBLE)

    def test_second_map_page(self):
        vm = VisibilityMap()
        vm.set(40000, ALL_VISIBLE)
        self.assertEqual(len(vm.pages), 2)
        self.assertEqual(vm.count(), (1, 0))

    def test_count(self):
        self.assertEqual(all_visible(10, frozen={1, 2}).count(), (10, 2))


class SkipTest(unittest.TestCase):
    def test_nothing_visible_scans_all(self):
        self.assertEqual(scan_blocks(VisibilityMap(), 5)[0], [0, 1, 2, 3, 4])

    def test_last_page_always_scanned(self):
        self.assertEqual(scan_blocks(all_visible(100), 100), ([99], True))

    def test_short_runs_are_read(self):
        vm = all_visible(100)
        vm.clear(10)
        self.assertEqual(scan_blocks(vm, 100)[0], list(range(11)) + [99])

    def test_threshold_is_32(self):
        vm = all_visible(100)
        vm.clear(32)
        self.assertEqual(scan_blocks(vm, 100)[0], [32, 99])
        vm = all_visible(100)
        vm.clear(31)
        self.assertEqual(scan_blocks(vm, 100)[0], list(range(32)) + [99])

    def test_aggressive_skips_only_frozen(self):
        vm = all_visible(100, frozen=set(range(50)))
        blocks, skippedallvis = scan_blocks(vm, 100, aggressive=True)
        self.assertEqual(blocks, list(range(50, 100)))
        self.assertFalse(skippedallvis)

    def test_disable_page_skipping(self):
        self.assertEqual(len(scan_blocks(all_visible(100), 100, skipwithvm=False)[0]), 100)


class FetchTest(unittest.TestCase):
    def test_fetch_only_where_not_all_visible(self):
        vm = all_visible(3)
        vm.clear(1)
        tids = [(b, o) for b in range(3) for o in (1, 2)]
        self.assertEqual(heap_fetches(tids, vm), 2)
        self.assertEqual(heap_fetches(tids, vm, lambda b: vm.set(b, ALL_VISIBLE)), 1)


class ReplayTest(unittest.TestCase):
    def test_records(self):
        vm = VisibilityMap()
        rows = [["0/1", "t", "3", "PRUNE_ON_ACCESS", "snapshotConflictHorizon: 5, vm_flags: 0x01"],
                ["0/1", "t_vm", "0", "PRUNE_ON_ACCESS", "snapshotConflictHorizon: 5, vm_flags: 0x01"],
                ["0/2", "t", "4", "PRUNE_ON_ACCESS", "snapshotConflictHorizon: 5"],
                ["0/3", "t", "3", "DELETE", "xmax: 9, off: 1, infobits: [], flags: 0x01"]]
        self.assertEqual(replay_records(vm, rows[:3]), [("PRUNE_ON_ACCESS", 3, "set", 1)])
        self.assertEqual(replay_records(vm, rows[3:]), [("DELETE", 3, "clear", 3)])
        self.assertEqual(vm.get_status(3), 0)


if __name__ == "__main__":
    unittest.main()
