"""Lesson 3: pglz, the varlena forms TOAST adds, and the toaster's rounds."""

import os
import random
import tempfile
import unittest

from tinypg import lz4, pglz, varatt
from tinypg.heapfile import HeapFile
from tinypg.heaptuple import HEAP_HASEXTERNAL, read_header
from tinypg.toast import (TOAST_DESC, TOAST_MAX_CHUNK_SIZE, TOAST_TUPLE_TARGET_MAIN,
                          TOAST_TUPLE_THRESHOLD, ToastRel, toast_compress_datum)


class PglzTest(unittest.TestCase):
    def test_constants(self):
        self.assertEqual((TOAST_TUPLE_THRESHOLD, TOAST_MAX_CHUNK_SIZE, TOAST_TUPLE_TARGET_MAIN),
                         (2032, 1996, 8160))

    def test_round_trip(self):
        rnd = random.Random(19)
        samples = [b"abc" * 1000, bytes(5000), "naïve café ".encode() * 300,
                   bytes(rnd.choice(b"abcd") for _ in range(20000)),
                   b"".join(rnd.choice([b"page ", b"tuple ", b"heap "]) for _ in range(3000))]
        for s in samples:
            c = pglz.compress(s)
            self.assertIsNotNone(c)
            self.assertEqual(pglz.decompress(c, len(s)), s)

    def test_gives_up(self):
        self.assertIsNone(pglz.compress(b"x" * 31))              # min_input_size 32
        self.assertIsNone(pglz.compress(os.urandom(4000)))       # saves under 25%

    def test_repeat_is_one_long_match(self):
        # 'x' literal, then back-references of offset 1, at most 273 bytes each
        c = pglz.compress(b"x" * 274)
        self.assertEqual(c, bytes([0b10, ord("x"), 0x0F, 0x01, 255]))

    def test_compressed_datum(self):
        d = toast_compress_datum(varatt.make_4b(b"x" * 2001), "p")
        self.assertTrue(varatt.is_4b_c(d))
        self.assertEqual(varatt.compressed_parts(d)[:2], (2001, varatt.TOAST_PGLZ_COMPRESSION_ID))
        self.assertIsNone(toast_compress_datum(varatt.make_4b(os.urandom(3000)), "p"))


class Lz4Test(unittest.TestCase):
    def test_block(self):
        # token 0x1E: 1 literal, then a match of 14 + 4 = 18 bytes at offset 1;
        # token 0x10: 1 literal, the end
        block = bytes([0x1E, ord("a"), 1, 0, 0x10, ord("b")])
        self.assertEqual(lz4.decompress(block, 20), b"a" * 19 + b"b")
        # a nibble of 15 takes more length bytes: 15 + 3 + 4 = 22 here
        block = bytes([0x1F, ord("a"), 1, 0, 3, 0x10, ord("b")])
        self.assertEqual(lz4.decompress(block, 24), b"a" * 23 + b"b")


class ToasterTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        oids = iter(range(16384, 17000))
        toast = ToastRel(HeapFile(os.path.join(self.dir.name, "toast"), TOAST_DESC), 99,
                         lambda: next(oids))
        self.t = HeapFile(os.path.join(self.dir.name, "t"),
                          [{"name": "id", "type": "int4"},
                           {"name": "body", "type": "text", "compression": "p"}], toast)

    def tearDown(self):
        self.dir.cleanup()

    def stored(self, tid):
        return self.t.read_page(tid[0]).get_item(tid[1])

    def test_threshold(self):
        self.assertEqual(len(self.stored(self.t.insert([1, "x" * 2000], xid=1))), 2032)
        self.assertLess(len(self.stored(self.t.insert([2, "x" * 2001], xid=1))), 100)

    def test_external_pointer(self):
        body = os.urandom(3000).hex()                # 6000 bytes pglz cannot shrink
        tid = self.t.insert([1, body], xid=7)
        tup = self.stored(tid)
        self.assertEqual(len(tup), 24 + 4 + 18)
        self.assertTrue(read_header(tup)["infomask"] & HEAP_HASEXTERNAL)
        rawsize, extinfo, valueid, relid = varatt.toast_pointer(tup[28:])
        self.assertEqual((rawsize, extinfo, valueid, relid), (6004, 6000, 16384, 99))
        chunks = [(seq, len(varatt.vardata_any(data))) for _, h, (cid, seq, data)
                  in self.t.toast.heap.scan_datums()]
        self.assertEqual([(int.from_bytes(s, "little"), n) for s, n in chunks],
                         [(0, 1996), (1, 1996), (2, 1996), (3, 12)])
        self.assertEqual(self.t.fetch(tid), [1, body])


if __name__ == "__main__":
    unittest.main()
