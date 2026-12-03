import unittest

from tinypg.heaptuple import (HEAP_HASNULL, HEAP_HASVARWIDTH, HEAP_XMAX_INVALID,
                              MAX_HEAP_TUPLES_PER_PAGE, SIZEOF_HEAP_TUPLE_HEADER,
                              decode_columns, form_tuple, read_header, set_ctid)

TYPES = ["int", "text"]


class HeapTupleTest(unittest.TestCase):
    def test_header_is_23_bytes_and_data_starts_at_24(self):
        self.assertEqual(SIZEOF_HEAP_TUPLE_HEADER, 23)
        tup = form_tuple([1, "apple"], TYPES, xmin=722)
        h = read_header(tup)
        self.assertEqual(h["hoff"], 24)
        self.assertEqual(len(tup), 24 + 4 + 1 + 5)

    def test_bytes_of_one_tuple(self):
        tup = form_tuple([1, "apple"], TYPES, xmin=722)
        set_ctid(tup, 0, 1)
        self.assertEqual(bytes(tup).hex(),
                         "d2020000" "00000000" "00000000"   # xmin xmax cid
                         "000000000100"                     # ctid (0,1)
                         "0200" "0208" "18" "00"            # infomask2 infomask hoff pad
                         "01000000" "0d6170706c65")          # 1, 'apple'

    def test_infomask(self):
        h = read_header(form_tuple([1, "a"], TYPES, xmin=5))
        self.assertEqual(h["infomask"], HEAP_XMAX_INVALID | HEAP_HASVARWIDTH)
        self.assertEqual(h["infomask2"], 2)
        h = read_header(form_tuple([5, None], TYPES, xmin=5))
        self.assertEqual(h["infomask"], HEAP_XMAX_INVALID | HEAP_HASNULL)

    def test_null_bitmap(self):
        tup = form_tuple([5, None], TYPES, xmin=726)
        self.assertEqual(tup[23], 0b01)            # column 1 present, 2 null
        self.assertEqual(read_header(tup)["hoff"], 24)
        self.assertEqual(decode_columns(tup, TYPES), [5, None])
        nine = form_tuple([None] + [1] * 8, ["int"] * 9, xmin=1)
        self.assertEqual(read_header(nine)["hoff"], 32)   # 23 + 2 bitmap bytes -> 32

    def test_ctid(self):
        tup = form_tuple([1, "x"], TYPES, xmin=1)
        set_ctid(tup, 70000, 3)
        self.assertEqual(read_header(tup)["ctid"], (70000, 3))

    def test_round_trip(self):
        for row in ([1, "apple"], [-7, ""], [0, "é" * 50], [2**31 - 1, "x" * 300],
                    [None, "y"], [None, None]):
            self.assertEqual(decode_columns(form_tuple(row, TYPES, xmin=1), TYPES), row)

    def test_long_text_gets_a_4_byte_header(self):
        tup = form_tuple([1, "x" * 200], TYPES, xmin=1)
        self.assertEqual(bytes(tup[28:32]).hex(), (204 << 2).to_bytes(4, "little").hex())

    def test_toast_threshold(self):
        form_tuple([1, "x" * 2000], TYPES, xmin=1)
        with self.assertRaises(ValueError):
            form_tuple([1, "x" * 2010], TYPES, xmin=1)

    def test_max_heap_tuples_per_page(self):
        self.assertEqual(MAX_HEAP_TUPLES_PER_PAGE, 291)


if __name__ == "__main__":
    unittest.main()
