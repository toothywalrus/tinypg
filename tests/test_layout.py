import datetime
import unittest
import uuid

from tinypg.heaptuple import (deform_tuple, fill_tuple, form_tuple, make_desc, read_header,
                              to_datums)
from tinypg.page import maxalign
from tinypg.types import lookup


class LayoutTest(unittest.TestCase):
    def test_column_order_changes_the_length(self):
        ib = form_tuple([1, 2], ["int", "bigint"], xmin=1)
        bi = form_tuple([2, 1], ["bigint", "int"], xmin=1)
        self.assertEqual((len(ib), len(bi)), (40, 36))
        self.assertEqual(bytes(ib[24:]).hex(), "01000000" "00000000" "0200000000000000")
        # on the page both take MAXALIGN(len) = 40
        self.assertEqual((maxalign(len(ib)), maxalign(len(bi))), (40, 40))

    def test_nulls_take_no_bytes_and_move_what_follows(self):
        desc = make_desc(["bool", "bigint", "bool", "bigint", "bool", "bigint"])
        data, bitmap, _, placed = fill_tuple(to_datums([True, None, True, 4, None, 6], desc), desc)
        self.assertEqual(bitmap, bytearray([0b101101]))
        self.assertEqual([p and p[1] for p in placed], [0, None, 1, 8, None, 16])
        self.assertEqual(len(data), 24)

    def test_fixed_length_encodings(self):
        self.assertEqual(lookup("date").encode(datetime.date(2026, 12, 3)).hex(), "69260000")
        self.assertEqual(lookup("timestamp").encode(
            datetime.datetime(2026, 12, 3, 12, 34, 56, 789000)).hex(), "08867cc1b8040300")
        self.assertEqual(lookup("real").encode(1.5).hex(), "0000c03f")
        u = uuid.UUID("a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11")
        self.assertEqual(lookup("uuid").encode(u).hex(), u.hex)

    def test_short_and_long_varlena(self):
        desc = ["bool", "text"]
        short = form_tuple([True, "a" * 126], desc, xmin=1)
        long = form_tuple([True, "a" * 127], desc, xmin=1)
        self.assertEqual(bytes(short[24:26]).hex(), "01ff")          # 127 << 1 | 1
        self.assertEqual(bytes(long[24:32]).hex(), "010000000c020000")  # pad, 131 << 2
        self.assertEqual((len(short), len(long)), (152, 159))

    def test_reader_peeks_past_padding(self):
        desc = ["bool", "text", "bool", "text"]
        for row in ([True, "x" * 200, False, "y"], [False, "y", True, "x" * 200],
                    [True, "", None, "z" * 127]):
            self.assertEqual(deform_tuple(form_tuple(row, desc, xmin=1), desc), row)

    def test_storage_plain_is_never_packed_by_fill_val(self):
        tup = form_tuple(["hello"], ["text:p"], xmin=1)
        self.assertEqual(bytes(tup[24:]).hex(), "24000000" + b"hello".hex())
        self.assertEqual(read_header(tup)["hoff"], 24)


if __name__ == "__main__":
    unittest.main()
