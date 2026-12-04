"""Lesson 10: row versions on cases the recording doesn't reach."""

import json
import os
import unittest

from tinypg.heaptuple import form_tuple, read_header
from tinypg.page import Page
from tinypg.versions import (HEAP_HOT_UPDATED, HEAP_KEYS_UPDATED, HEAP_ONLY_TUPLE,
                             HEAP_XMAX_INVALID,
                             flag_names, heap_delete, heap_update, latest_tid,
                             page_set_prunable)

DESC = ["int4", "int4"]
FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_versions.json")


def page_with(*rows, xid=100):
    page = Page()
    page.init()
    for r in rows:
        off = page.add_item(bytes(form_tuple(r, DESC, xmin=xid)))
        lp = page.item_id(off)
        page.data[lp.off + 12:lp.off + 18] = bytes([0, 0, 0, 0, off, 0])
    return page


def header(page, n):
    return read_header(page.get_item(n))


class VersionsTest(unittest.TestCase):
    def test_flag_names(self):
        self.assertEqual(flag_names(0x0900, 0x4002), ["HEAP_XMIN_COMMITTED", "HEAP_XMAX_INVALID",
                                                      "HEAP_HOT_UPDATED"])

    def test_hot_update_then_delete(self):
        page = page_with([1, 1])
        new = heap_update(page, 0, 1, form_tuple([1, 2], DESC, xmin=0), 101)
        self.assertTrue(header(page, 1)["infomask2"] & HEAP_HOT_UPDATED)
        self.assertTrue(header(page, new)["infomask2"] & HEAP_ONLY_TUPLE)
        self.assertFalse(header(page, 1)["infomask2"] & HEAP_KEYS_UPDATED)
        heap_delete(page, 0, new, 102)
        h = header(page, new)
        self.assertEqual((h["xmax"], h["ctid"]), (102, (0, new)))
        self.assertTrue(h["infomask2"] & HEAP_KEYS_UPDATED)
        self.assertFalse(h["infomask"] & HEAP_XMAX_INVALID)

    def test_delete_clears_hot_updated(self):
        """lp 5 of the recorded last page: HOT_UPDATED by the aborted xid
        669, its xmax since marked invalid. Deleting it clears the HOT flag
        and points t_ctid back at itself, as heap_delete() does."""
        with open(FIXTURE) as f:
            page = Page(bytearray.fromhex(json.load(f)["final"]))
        self.assertTrue(header(page, 5)["infomask2"] & HEAP_HOT_UPDATED)
        heap_delete(page, 0, 5, 700)
        h = header(page, 5)
        self.assertFalse(h["infomask2"] & HEAP_HOT_UPDATED)
        self.assertEqual((h["xmax"], h["ctid"]), (700, (0, 5)))

    def test_combo_cid_and_live_xmax_are_left_out(self):
        page = page_with([1, 1])
        with self.assertRaises(NotImplementedError):
            heap_delete(page, 0, 1, 100)                 # the inserter itself
        heap_delete(page, 0, 1, 101)
        with self.assertRaises(NotImplementedError):
            heap_delete(page, 0, 1, 102)                 # xmax already set

    def test_new_version_must_fit(self):
        page = page_with([1, 1])
        big = bytes(8200)
        with self.assertRaises(NotImplementedError):
            heap_update(page, 0, 1, big, 101)

    def test_chain_stops_at_an_unrelated_version(self):
        page = page_with([1, 1], [2, 2])
        heap_update(page, 0, 1, form_tuple([1, 5], DESC, xmin=0), 101)    # lp 3
        # pretend lp 3 was reused by another transaction: its xmin no longer matches
        lp = page.item_id(3)
        page.data[lp.off:lp.off + 4] = (999).to_bytes(4, "little")
        tid, path = latest_tid(page, 0, 1, lambda h: True)
        self.assertEqual((tid, path), ((0, 1), [1]))

    def test_prune_xid_keeps_the_oldest(self):
        page = page_with([1, 1])
        page.set_header(prune_xid=0)
        page_set_prunable(page, 200)
        page_set_prunable(page, 150)
        page_set_prunable(page, 300)
        self.assertEqual(page.header().prune_xid, 150)
        page_set_prunable(page, 0xFFFFFF00)          # precedes 150 modulo 2^32
        self.assertEqual(page.header().prune_xid, 0xFFFFFF00)


if __name__ == "__main__":
    unittest.main()
