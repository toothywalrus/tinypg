"""Lesson 8 on its own: replaying a log tinypg wrote itself over files a
"crash" left behind. A page with an image is restored whatever the file
holds; a page whose pd_lsn is already at a record's end is skipped; a
record past it is applied; the log ends at the first invalid record."""

import os
import shutil
import struct
import tempfile
import unittest

from tinypg.bufmgr import FileSmgr, InvalidPage, RelFileLocator, SharedBuffers
from tinypg.checkpoint import WAL_LEVEL_REPLICA, CheckPoint, create_checkpoint
from tinypg.heapfile import HeapFile
from tinypg.heaptuple import read_header
from tinypg.page import BLCKSZ, Page
from tinypg.recovery import (CONTROL, CONTROL_CRC, DONE, NEEDS_REDO, RESTORED, read_control,
                             recover)
from tinypg.crc32c import crc32c
from tinypg.wal import WAL, InvalidRecord, read_next_record

REL = RelFileLocator(1663, 5, 16384)
START = 0x1000028


def control_file(redo, checkpoint, counters):
    """A pg_control with the fields recovery reads and a correct CRC."""
    data = bytearray(8192)
    CONTROL.pack_into(data, 0, 1, 1905, 0, 6, 0, checkpoint)
    data[CONTROL.size:CONTROL.size + 96] = counters._replace(redo=redo).pack()
    struct.pack_into("<I", data, CONTROL_CRC, crc32c(data[:CONTROL_CRC]))
    return bytes(data)


class RecoveryTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "t")
        self.wal = WAL(START)
        self.pool = SharedBuffers(8, FileSmgr(), data_checksums=True)
        self.pool.wal = self.wal
        self.t = HeapFile(self.path, ["int4", "text"], pool=self.pool, locator=REL, wal=self.wal)
        self.t.insert([1, "one"], xid=700)
        self.counters = CheckPoint(0, 1, 1, True, WAL_LEVEL_REPLICA, False, 701, 16400,
                                   1, 0, 700, 1, 1, 1, 0, 0, 0, 701)
        redo, self.ck, _, _ = create_checkpoint(self.pool, self.wal, self.t.backend, self.counters)
        self.control = control_file(redo, self.ck, self.counters)
        with open(self.path, "rb") as f:
            self.checkpointed = f.read()

    def tearDown(self):
        self.dir.cleanup()

    def crash(self, page_in_file=None):
        """The table's file as it is now (or with block 0 replaced), and a
        fresh pool: what is in tinypg's buffers is lost."""
        if page_in_file is not None:
            with open(self.path, "r+b") as f:
                f.write(page_in_file)
        pool = SharedBuffers(8, FileSmgr(), data_checksums=True)
        pool.smgr.register(REL, self.path)
        self.wal.flush(self.wal.insert_lsn)
        log = self.wal

        def get(pos, n):
            return log.read(pos, pos + n)
        return recover(pool, self.control, get, log.seg_size)

    def actions(self, r):
        return [s.blocks[0][1] for s in r.steps if s.blocks]

    def rows(self):
        with open(self.path, "rb") as f:
            page = Page(f.read(BLCKSZ))
        return [read_header(page.get_item(o))["xmin"] for o in range(1, page.max_offset() + 1)]

    def test_control_file(self):
        c = read_control(self.control)
        self.assertTrue(c.crc_ok)
        self.assertEqual((c.state_name, c.checkpoint), ("in production", self.ck))
        bad = bytearray(self.control)
        bad[40] ^= 1
        self.assertFalse(read_control(bytes(bad)).crc_ok)

    def test_image_restores_a_torn_page(self):
        self.t.insert([2, "two"], xid=702)       # first change since the redo point: an image
        self.t.insert([3, "three"], xid=702)
        torn = bytearray(self.checkpointed[:BLCKSZ])
        torn[4096:] = bytes(4096)                # half of it lost
        r = self.crash(bytes(torn))
        self.assertEqual(self.actions(r), [RESTORED, NEEDS_REDO])
        self.assertEqual(self.rows(), [700, 702, 702])
        self.assertIn("invalid record length", r.result.why)

    def test_a_page_already_written_is_skipped(self):
        self.wal.full_page_writes = False
        self.t.insert([2, "two"], xid=702)
        self.t.backend.flush_all()               # the page reaches its file
        self.t.insert([3, "three"], xid=703)
        r = self.crash()
        self.assertEqual(self.actions(r), [DONE, NEEDS_REDO])
        self.assertEqual(self.rows(), [700, 702, 703])

    def test_without_an_image_a_torn_page_stops_recovery(self):
        self.wal.full_page_writes = False
        self.t.insert([2, "two"], xid=702)
        torn = bytearray(self.checkpointed[:BLCKSZ])
        torn[4096:] = b"\xff" * 4096
        with self.assertRaises(InvalidPage):
            self.crash(bytes(torn))

    def test_replayed_tuple_has_first_command_id(self):
        self.t.insert([2, "two"], xid=702, cid=0)
        self.t.insert([3, "three"], xid=702, cid=1)
        self.crash()
        with open(self.path, "rb") as f:
            page = Page(f.read(BLCKSZ))
        self.assertEqual(read_header(page.get_item(3))["cid"], 0)

    def test_the_log_ends_at_a_wrong_prev_link(self):
        start = self.wal.insert_lsn
        self.t.insert([2, "two"], xid=702)
        get = lambda pos, n: self.wal.read(pos, pos + n)      # noqa: E731
        self.assertEqual(read_next_record(get, start, self.wal.records[-2][0]).start, start)
        with self.assertRaisesRegex(InvalidRecord, "incorrect prev-link"):
            read_next_record(get, start, start - 8)


if __name__ == "__main__":
    unittest.main()
