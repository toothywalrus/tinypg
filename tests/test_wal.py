"""Lesson 6: the write-ahead log on its own: CRC-32C, the record layout,
records running on across WAL pages, page headers, reading records back,
and the rule that the log is flushed before a page is written."""

import os
import struct
import tempfile
import unittest

from tinypg.bufmgr import RelFileLocator, SharedBuffers
from tinypg.crc32c import crc32c
from tinypg.heapfile import HeapFile
from tinypg.page import BLCKSZ, Page
from tinypg.wal import (WAL, XLOG_BLCKSZ, XLP_FIRST_IS_CONTRECORD, XLP_LONG_HEADER, BlockRef,
                        RM_HEAP_ID, assemble, next_start, read_record)

REL = (1663, 5, 16384)
START = 0x1000028          # just after the first page header of 0/01000000's segment


class Crc32cTest(unittest.TestCase):
    def test_check_value(self):
        # the standard check value of CRC-32C (RFC 3720's iSCSI CRC)
        self.assertEqual(crc32c(b"123456789"), 0xE3069283)

    def test_chains(self):
        self.assertEqual(crc32c(b"6789", crc32c(b"12345")), crc32c(b"123456789"))


class AssembleTest(unittest.TestCase):
    def test_heap_insert_layout(self):
        rec = assemble(RM_HEAP_ID, 0x80, 700, [BlockRef(0, REL, 3, b"x" * 10, will_init=True)],
                       b"\x01\x00\x00")
        tot, xid, prev, info, rmid, crc = struct.unpack_from("<IIQBBxxI", rec)
        self.assertEqual((tot, xid, prev, info, rmid, crc), (len(rec), 700, 0, 0x80, 10, 0))
        # block header: id 0, WILL_INIT|HAS_DATA, 10 bytes; locator; block; main data header
        self.assertEqual(rec[24:28], bytes([0, 0x60, 10, 0]))
        self.assertEqual(struct.unpack_from("<IIII", rec, 28), (*REL, 3))
        self.assertEqual(rec[44:46], bytes([255, 3]))
        self.assertEqual(rec[46:], b"x" * 10 + b"\x01\x00\x00")    # block data, then main

    def test_same_rel(self):
        rec = assemble(RM_HEAP_ID, 0, 1, [BlockRef(0, REL, 1, b"a"), BlockRef(1, REL, 2, b"b")])
        self.assertEqual(rec[44:48], bytes([1, 0xA0, 1, 0]))       # SAME_REL, no locator
        self.assertEqual(struct.unpack_from("<I", rec, 48)[0], 2)


class InsertTest(unittest.TestCase):
    def rec(self, n):
        return assemble(RM_HEAP_ID, 0, 1, main=b"m" * n)

    def test_maxaligned_and_chained(self):
        wal = WAL(START, prev_lsn=123)
        s1, e1 = wal.insert(self.rec(10))         # 24 + 2 + 10 = 36 bytes
        s2, e2 = wal.insert(self.rec(10))
        self.assertEqual((s1, e1, s2), (START, START + 40, START + 40))
        self.assertEqual(read_record(lambda p, n: wal.read(p, p + n), s1).prev, 123)
        self.assertEqual(read_record(lambda p, n: wal.read(p, p + n), s2).prev, s1)

    def test_runs_on_across_a_page(self):
        wal = WAL(START + XLOG_BLCKSZ - 40 - 64)  # 64 bytes left on the page
        start, end = wal.insert(self.rec(200))    # 24 + 2 + 200 = 226 bytes
        page = wal.pages[0x1000000 + XLOG_BLCKSZ]
        info, = struct.unpack_from("<H", page, 2)
        rem, = struct.unpack_from("<I", page, 16)
        self.assertEqual((info, rem), (XLP_FIRST_IS_CONTRECORD, 226 - 64))
        self.assertEqual(end, 0x1000000 + XLOG_BLCKSZ + 24 + 232 - 64)
        r = read_record(lambda p, n: wal.read(p, p + n), start)
        self.assertTrue(r.crc_ok)
        self.assertEqual((r.pages_crossed, r.main), (1, b"m" * 200))

    def test_ends_on_a_page_boundary(self):
        wal = WAL(START + XLOG_BLCKSZ - 40 - 40)  # 40 bytes left: a 40-byte record fills them
        start, end = wal.insert(self.rec(14))     # 24 + 2 + 14 = 40
        self.assertEqual(end, 0x1000000 + XLOG_BLCKSZ)            # the end is the boundary
        self.assertEqual(wal.insert_lsn, end + 24)                # the next starts after a header
        self.assertEqual(next_start(end), end + 24)

    def test_long_header_at_a_segment_start(self):
        seg = 16 * 1024 * 1024
        wal = WAL(seg - 16, sysid=42)
        wal.insert(self.rec(100))
        page = wal.pages[seg]
        info, = struct.unpack_from("<H", page, 2)
        self.assertEqual(info, XLP_FIRST_IS_CONTRECORD | XLP_LONG_HEADER)
        self.assertEqual(struct.unpack_from("<QII", page, 24), (42, seg, XLOG_BLCKSZ))
        self.assertEqual(wal.insert_lsn, seg + 40 + 128 - 16)

    def test_crc_catches_a_flipped_bit(self):
        wal = WAL(START)
        start, _ = wal.insert(self.rec(10))
        page = wal.pages[0x1000000]
        page[start - 0x1000000 + 30] ^= 1
        self.assertFalse(read_record(lambda p, n: wal.read(p, p + n), start).crc_ok)


class WalRuleTest(unittest.TestCase):
    def test_pool_flushes_the_log_before_writing(self):
        with tempfile.TemporaryDirectory() as d:
            wal = WAL(START)
            pool = SharedBuffers(3)
            pool.wal = wal
            t = HeapFile(os.path.join(d, "t"), ["int4", "text"], pool=pool,
                         locator=RelFileLocator(*REL), wal=wal)
            t.insert([1, "x" * 100], xid=700)
            lsn = t.read_page(0).header().lsn
            self.assertEqual(lsn, wal.records[-1][1])             # pd_lsn: the record's end
            self.assertLess(wal.flushed, lsn)                     # nothing has asked yet
            buf = pool.table[next(iter(pool.table))]
            self.assertEqual(pool.evict_unpinned(buf, t.backend), (True, True))
            self.assertGreaterEqual(wal.flushed, lsn)
            with open(os.path.join(d, "t"), "rb") as f:
                self.assertEqual(Page(f.read(BLCKSZ)).header().lsn, lsn)

    def test_direct_writes_flush_first(self):
        with tempfile.TemporaryDirectory() as d:
            wal = WAL(START)
            t = HeapFile(os.path.join(d, "t"), ["int4"], wal=wal)
            for i in range(3):
                t.insert([i], xid=700)
            self.assertEqual(wal.flushed, wal.records[-1][1])
            self.assertEqual([r[2][17] for r in wal.records], [RM_HEAP_ID] * 3)
            self.assertEqual([r[2][16] for r in wal.records], [0x80, 0, 0])   # INIT_PAGE first
