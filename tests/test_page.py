import unittest

from tinypg.page import (BLCKSZ, LP_NORMAL, SIZE_OF_PAGE_HEADER, Page, PageFull,
                         maxalign, pack_item_id, unpack_item_id)


class PageTest(unittest.TestCase):
    def test_new_page_matches_page_init(self):
        h = Page().header()
        self.assertEqual(SIZE_OF_PAGE_HEADER, 24)
        self.assertEqual((h.lower, h.upper, h.special), (24, BLCKSZ, BLCKSZ))
        self.assertEqual(h.pagesize_version, 8192 | 4)
        self.assertEqual((h.lsn, h.checksum, h.flags, h.prune_xid), (0, 0, 0, 0))

    def test_lsn_is_stored_as_two_halves_high_first(self):
        p = Page()
        p.set_header(lsn=0x0000000102432030)
        self.assertEqual(bytes(p.data[:8]).hex(), "01000000" "30204302")
        self.assertEqual(p.header().lsn, 0x0000000102432030)

    def test_item_id_bit_fields(self):
        word = pack_item_id(8152, LP_NORMAL, 34)
        self.assertEqual(word.to_bytes(4, "little").hex(), "d89f4400")
        self.assertEqual(unpack_item_id(word), (8152, LP_NORMAL, 34))

    def test_line_pointers_grow_up_items_grow_down(self):
        p = Page()
        self.assertEqual(p.add_item(b"x" * 34), 1)
        self.assertEqual(p.add_item(b"y" * 32), 2)
        h = p.header()
        self.assertEqual((h.lower, h.upper), (32, 8192 - 40 - 32))
        self.assertEqual(p.item_id(1), (8152, LP_NORMAL, 34))
        self.assertEqual(p.item_id(2), (8120, LP_NORMAL, 32))
        self.assertEqual(p.get_item(1), b"x" * 34)
        self.assertEqual(bytes(p.data[8186:8192]), bytes(6))   # padding stays zero

    def test_offset_numbers_start_at_one(self):
        p = Page()
        p.add_item(b"a")
        with self.assertRaises(IndexError):
            p.item_id(0)
        with self.assertRaises(IndexError):
            p.item_id(2)

    def test_full_page_refuses(self):
        p = Page()
        n = 0
        while True:
            try:
                p.add_item(bytes(36))
                n += 1
            except PageFull:
                break
        # each item costs 4 bytes of line pointer + 40 bytes of tuple
        self.assertEqual(n, (BLCKSZ - 24) // 44)
        self.assertLess(p.free_space(), 40)

    def test_maxalign(self):
        self.assertEqual([maxalign(n) for n in (0, 1, 8, 23, 34)], [0, 8, 8, 24, 40])


if __name__ == "__main__":
    unittest.main()
