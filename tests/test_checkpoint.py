"""Lesson 7 on its own: page checksums, full-page images and their hole,
FPI_FOR_HINT, and a checkpoint that moves the redo point and writes the
dirty buffers with their checksums."""

import os
import struct
import tempfile
import unittest

from tinypg.bufmgr import RelFileLocator, SharedBuffers
from tinypg.checkpoint import WAL_LEVEL_REPLICA, CheckPoint, create_checkpoint
from tinypg.checksum import pg_checksum_page
from tinypg.heapfile import HeapFile
from tinypg.page import BLCKSZ, Page
from tinypg.wal import (WAL, BKPBLOCK_HAS_DATA, BKPBLOCK_HAS_IMAGE, BlockRef, RM_HEAP_ID,
                        XLOG_FPI_FOR_HINT, assemble, decode, page_lsn)

REL = RelFileLocator(1663, 5, 16384)
START = 0x1000028


def a_page(lsn):
    page = Page()
    page.init()
    page.add_item(b"x" * 100)
    page.set_header(lsn=lsn)
    return page


class ChecksumTest(unittest.TestCase):
    def test_block_number_is_mixed_in(self):
        page = bytes(a_page(0x1000).data)
        sums = {pg_checksum_page(page, b) for b in range(50)}
        self.assertEqual(len(sums), 50)
        self.assertTrue(all(1 <= s <= 65535 for s in sums))

    def test_pd_checksum_itself_is_ignored(self):
        page = bytearray(a_page(0x1000).data)
        before = pg_checksum_page(page, 3)
        page[8:10] = b"\xff\xff"
        self.assertEqual(pg_checksum_page(page, 3), before)


class FullPageImageTest(unittest.TestCase):
    def block(self, lsn, **kw):
        page = a_page(lsn)
        return BlockRef(0, REL, 7, b"d" * 20, page=bytes(page.data), **kw), page

    def test_first_change_after_redo_logs_the_page(self):
        b, page = self.block(0x500)
        rec = assemble(RM_HEAP_ID, 0, 1, [b], b"m", redo_lsn=0x500)
        blocks, _ = decode(rec)
        h = page.header()
        self.assertEqual(blocks[0]["flags"] & (BKPBLOCK_HAS_IMAGE | BKPBLOCK_HAS_DATA),
                         BKPBLOCK_HAS_IMAGE)                   # the data is in the image
        self.assertEqual(blocks[0]["image"], {"length": BLCKSZ - (h.upper - h.lower),
                                              "hole_offset": h.lower, "bimg_info": 0x03})
        self.assertEqual(blocks[0]["image_bytes"],
                         bytes(page.data[:h.lower]) + bytes(page.data[h.upper:]))

    def test_later_changes_do_not(self):
        b, _ = self.block(0x501)
        blocks, _ = decode(assemble(RM_HEAP_ID, 0, 1, [b], b"m", redo_lsn=0x500))
        self.assertEqual((blocks[0]["image"], blocks[0]["data"]), (None, b"d" * 20))

    def test_will_init_and_full_page_writes_off(self):
        b, _ = self.block(0x100, will_init=True)
        self.assertIsNone(decode(assemble(RM_HEAP_ID, 0, 1, [b], redo_lsn=0x500))[0][0]["image"])
        b, _ = self.block(0x100)
        rec = assemble(RM_HEAP_ID, 0, 1, [b], redo_lsn=0x500, full_page_writes=False)
        self.assertIsNone(decode(rec)[0][0]["image"])


class HintAndCheckpointTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.wal = WAL(START)
        self.pool = SharedBuffers(8, data_checksums=True)
        self.pool.wal = self.wal
        self.t = HeapFile(os.path.join(self.dir.name, "t"), ["int4"], pool=self.pool,
                          locator=REL, wal=self.wal)
        for i in range(5):
            self.t.insert([i], xid=700)
        self.counters = CheckPoint(0, 1, 1, True, WAL_LEVEL_REPLICA, False, 701, 16400,
                                   1, 0, 700, 1, 1, 1, 0, 0, 0, 701)

    def tearDown(self):
        self.dir.cleanup()

    def test_checkpoint(self):
        redo, start, end, written = create_checkpoint(self.pool, self.wal, self.t.backend,
                                                      self.counters)
        self.assertEqual((self.wal.redo_lsn, self.wal.flushed), (redo, end))
        self.assertEqual([tag.block for tag in written], [0])
        with open(self.t.path, "rb") as f:
            page = f.read(BLCKSZ)
        self.assertEqual(struct.unpack_from("<H", page, 8)[0], pg_checksum_page(page, 0))
        self.assertEqual(CheckPoint.unpack(decode(self.wal.records[-1][2])[1]).redo, redo)
        # the next change to the page logs it whole
        self.t.insert([9], xid=702)
        self.assertIsNotNone(decode(self.wal.records[-1][2])[0][0]["image"])

    def test_hint_after_a_checkpoint_logs_the_page_once(self):
        create_checkpoint(self.pool, self.wal, self.t.backend, self.counters)
        n = len(self.wal.records)
        self.assertEqual(self.t.set_xmin_committed(0), 5)
        start, end, rec = self.wal.records[-1]
        self.assertEqual((len(self.wal.records), rec[16], rec[17]), (n + 1, XLOG_FPI_FOR_HINT, 0))
        self.assertEqual(page_lsn(self.t.read_page(0).data), end)
        self.assertEqual(self.t.set_xmin_committed(0), 0)       # nothing left to set
        self.assertEqual(len(self.wal.records), n + 1)
