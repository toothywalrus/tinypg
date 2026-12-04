"""Crash recovery: replaying the log from the last checkpoint's redo point
(StartupXLOG() in xlog.c; InitWalRecovery(), PerformWalRecovery() and
ApplyWalRecord() in xlogrecovery.c; XLogReadBufferForRedoExtended() in
xlogutils.c; heap_xlog_insert() in heapam_xlog.c; xlog_redo() in xlog.c).

After a crash the data files hold whatever pages were written before it:
some older than the log, and perhaps one torn by a write cut short.
Recovery:
1. reads global/pg_control: where the last checkpoint record is, and a
   copy of it, with the redo point;
2. reads that checkpoint record, then starts reading at the redo point;
3. reads records forward, each one's xl_prev naming the one before, until
   the bytes at the next position aren't a valid record (a zero length, a
   wrong prev-link, a bad CRC): that is where the log ends;
4. hands each record to its resource manager's redo function. A page the
   record names is restored from the record's image if it has one, whatever
   the file holds; otherwise the page is read, and the change applied only
   if the record ends past the page's pd_lsn;
5. finishes with a checkpoint, which writes the replayed pages out.

tinypg replays what it logs itself: heap inserts, full-page images and
FPI_FOR_HINT, and checkpoint, running-transactions and commit records,
which change no page. Records for relations it has no file for are
skipped. Left out: archive recovery and standbys, timelines, backup
labels, consistency points, prefetching, compressed images, and the end
of recovery besides the checkpoint (switching to a new WAL page, the
commit log's tail, unlogged relations).
"""

import struct
from typing import NamedTuple

from .bufmgr import EXCLUSIVE, Backend, InvalidPage, RelFileLocator
from .checkpoint import CHECKPOINT, CheckPoint
from .crc32c import crc32c
from .heaptuple import TUPLE_HEADER
from .page import BLCKSZ, PD_ALL_VISIBLE, Page, add_item_at
from .wal import (BKPIMAGE_APPLY, BKPIMAGE_HAS_HOLE, HEAP_HEADER, HEAP_INSERT, RM_HEAP_ID,
                  RM_XACT_ID, RM_XLOG_ID, SIZEOF_HEAP_TUPLE_HEADER, XLH_INSERT_ALL_VISIBLE_CLEARED,
                  XLOG_CHECKPOINT_ONLINE, XLOG_CHECKPOINT_REDO, XLOG_FPI_FOR_HINT,
                  XLOG_HEAP_INIT_PAGE, InvalidRecord, next_start, page_lsn, read_next_record)

# ControlFileData (pg_control.h), the fields recovery starts from:
# system_identifier, pg_control_version, catalog_version_no, state, time,
# checkPoint; then checkPointCopy, a CheckPoint. The CRC follows the rest
# of the struct: at offset 308 in 19 on a 64-bit machine.
CONTROL = struct.Struct("<QIIi4xqQ")
CONTROL_CHECKPOINT_COPY = CONTROL.size            # 40
CONTROL_CRC = 308
DB_STATES = ("starting up", "shut down", "shut down in recovery", "shutting down",
             "in crash recovery", "in archive recovery", "in production")

XLOG_CHECKPOINT_SHUTDOWN = 0x00
XLOG_FPI = 0xB0
XLOG_XACT_COMMIT, XLOG_XACT_ABORT = 0x00, 0x20
XLOG_XACT_OPMASK = 0x70
FIRST_NORMAL_XID = 3
FIRST_COMMAND_ID = 0
HEAP_XMIN_FROZEN = 0x0300

# XLogRedoAction
NEEDS_REDO, DONE, RESTORED, NOTFOUND = "needs redo", "done", "restored", "not found"


class ControlFile(NamedTuple):
    system_identifier: int
    version: int
    catalog_version: int
    state: int
    time: int
    checkpoint: int           # where the last checkpoint record starts
    checkpoint_copy: CheckPoint
    crc_ok: bool

    @property
    def state_name(self):
        return DB_STATES[self.state]


def read_control(data):
    """global/pg_control: the fields above, and whether its CRC checks out."""
    sysid, version, catversion, state, time, checkpoint = CONTROL.unpack_from(data)
    copy = CheckPoint.unpack(data[CONTROL_CHECKPOINT_COPY:CONTROL_CHECKPOINT_COPY + CHECKPOINT.size])
    crc, = struct.unpack_from("<I", data, CONTROL_CRC)
    return ControlFile(sysid, version, catversion, state, time, checkpoint, copy,
                       crc32c(data[:CONTROL_CRC]) == crc)


def restore_image(block):
    """RestoreBlockImage(): the page from a record's image, its hole
    filled with zeros."""
    im = block["image"]
    if im["bimg_info"] & ~(BKPIMAGE_HAS_HOLE | BKPIMAGE_APPLY):
        raise NotImplementedError("compressed page images")
    data = block["image_bytes"]
    hole = BLCKSZ - im["length"] if im["bimg_info"] & BKPIMAGE_HAS_HOLE else 0
    off = im["hole_offset"]
    return bytes(data[:off]) + bytes(hole) + bytes(data[off:])


class Step(NamedTuple):
    """What replaying one record did: the record, then for each block it
    names (locator, block, action, pd_lsn before, pd_lsn after) and a note."""
    record: object
    blocks: list
    note: str


class Recovery:
    """Replays records through a pool of shared buffers. pool.smgr must
    know the files of the relations to replay; records for others are
    skipped. committed and aborted collect the xids of commit and abort
    records (lesson 9 writes them to the commit log)."""

    def __init__(self, pool):
        self.pool = pool
        self.backend = Backend(pool)
        self.steps = []
        self.committed, self.aborted = [], []
        self.next_xid = None

    def known(self, block):
        return RelFileLocator(*block["locator"]) in self.pool.smgr.paths

    def read_buffer_for_redo(self, rec, block, init=False):
        """XLogReadBufferForRedoExtended(): (action, buffer, the pd_lsn the
        page had when read, or None if it wasn't). An image with
        BKPIMAGE_APPLY is restored whatever the page holds, and the page's
        LSN set to the record's end: RESTORED. A page redo rebuilds from
        nothing (init) is zeroed without being read: NEEDS_REDO. Otherwise
        the page is read, and the record applies only if it ends past
        pd_lsn: NEEDS_REDO, else DONE. The buffer comes back exclusively
        locked."""
        b = self.backend
        loc, fork, blk = RelFileLocator(*block["locator"]), block["fork"], block["block"]
        if block["image"] and block["image"]["bimg_info"] & BKPIMAGE_APPLY:
            buf = b.read_buffer(loc, fork, blk, zero=True)
            page = b.page(buf)
            page.data[:] = restore_image(block)
            if any(page.data[:24]):                     # not PageIsNew()
                page.set_header(lsn=rec.end)
            b.mark_dirty(buf)
            return RESTORED, buf, None
        if init:
            return NEEDS_REDO, b.read_buffer(loc, fork, blk, zero=True), None
        if blk >= self.pool.smgr.nblocks(loc, fork):
            return NOTFOUND, None, None
        buf = b.read_buffer(loc, fork, blk)
        b.lock(buf, EXCLUSIVE)
        seen = page_lsn(b.page(buf).data)
        if rec.end <= seen:
            return DONE, buf, seen
        return NEEDS_REDO, buf, seen

    # ---- redo functions ----

    def heap_redo(self, rec):
        if rec.info & 0x70 != 0x00:
            raise NotImplementedError(f"Heap record info 0x{rec.info:02X}")
        return self.heap_insert_redo(rec)

    def heap_insert_redo(self, rec):
        """heap_xlog_insert(): rebuild the tuple from the record's data
        (xl_heap_header, then everything after the 23-byte header) with
        t_xmin the record's xid, t_cid FirstCommandId and t_ctid its own
        place, and add it at the logged offset number."""
        offnum, flags = HEAP_INSERT.unpack_from(rec.main)
        block = rec.blocks[0]
        if rec.info & XLOG_HEAP_INIT_PAGE:
            action, buf, before = self.read_buffer_for_redo(rec, block, init=True)
            Page.over(self.pool.blocks[buf]).init()
        else:
            action, buf, before = self.read_buffer_for_redo(rec, block)
        if action == NEEDS_REDO:
            page = self.backend.page(buf)
            if page.max_offset() + 1 < offnum:
                raise RuntimeError("PANIC: invalid max offset number")
            data = block["data"]
            infomask2, infomask, hoff = HEAP_HEADER.unpack_from(data)
            tup = bytearray(SIZEOF_HEAP_TUPLE_HEADER) + data[HEAP_HEADER.size:]
            TUPLE_HEADER.pack_into(tup, 0, rec.xid, 0, FIRST_COMMAND_ID,
                                   block["block"] >> 16, block["block"] & 0xFFFF, offnum,
                                   infomask2, infomask, hoff)
            if add_item_at(page, tup, offnum) is None:
                raise RuntimeError("PANIC: failed to add tuple")
            h = page.header()
            if rec.xid >= FIRST_NORMAL_XID and infomask & HEAP_XMIN_FROZEN != HEAP_XMIN_FROZEN:
                if h.prune_xid == 0 or rec.xid < h.prune_xid:          # PageSetPrunable()
                    page.set_header(prune_xid=rec.xid)
            page.set_header(lsn=rec.end)
            if flags & XLH_INSERT_ALL_VISIBLE_CLEARED:
                page.set_header(flags=page.header().flags & ~PD_ALL_VISIBLE)
            self.backend.mark_dirty(buf)
        after = page_lsn(self.pool.blocks[buf]) if buf is not None else None
        if buf is not None:
            self.backend.unlock_release(buf)
        return [(block, action, before, after)], f"offset {offnum}"

    def xlog_redo(self, rec):
        """xlog_redo(): an FPI_FOR_HINT (or FPI) record restores its
        images; one without an image (full_page_writes off) does nothing.
        Checkpoint records change no page; the server takes counters from
        them (next xid, next OID...)."""
        info = rec.info & 0xF0
        if info in (XLOG_FPI, XLOG_FPI_FOR_HINT):
            done = []
            for block in rec.blocks:
                if not block["image"]:
                    continue
                action, buf, _ = self.read_buffer_for_redo(rec, block)
                assert action == RESTORED, "unexpected XLogReadBufferForRedo result"
                done.append((block, action, None, page_lsn(self.pool.blocks[buf])))
                self.backend.unlock_release(buf)
            return done, "" if done else "no image: nothing to do"
        if info in (XLOG_CHECKPOINT_ONLINE, XLOG_CHECKPOINT_SHUTDOWN):
            cp = CheckPoint.unpack(rec.main)
            self.next_xid = cp.next_xid
            return [], f"no page to change (next xid {cp.next_xid & 0xFFFFFFFF})"
        if info == XLOG_CHECKPOINT_REDO:
            return [], "no page to change"
        raise NotImplementedError(f"XLOG record info 0x{rec.info:02X}")

    def xact_redo(self, rec):
        """xact_redo() for a commit or abort with nothing but its time:
        the commit log gets the transaction's status (lesson 9)."""
        op = rec.info & XLOG_XACT_OPMASK
        if op == XLOG_XACT_COMMIT:
            self.committed.append(rec.xid)
            return [], f"no page to change; xid {rec.xid} committed (the commit log, lesson 9)"
        if op == XLOG_XACT_ABORT:
            self.aborted.append(rec.xid)
            return [], f"no page to change; xid {rec.xid} aborted (the commit log, lesson 9)"
        raise NotImplementedError(f"Transaction record info 0x{rec.info:02X}")

    def apply(self, rec):
        """ApplyWalRecord(): the record's resource manager's redo routine."""
        if rec.blocks and not any(self.known(b) for b in rec.blocks):
            step = Step(rec, [], "skipped: not one of tinypg's relations")
        elif rec.rmid == RM_HEAP_ID:
            step = Step(rec, *self.heap_redo(rec))
        elif rec.rmid == RM_XLOG_ID:
            step = Step(rec, *self.xlog_redo(rec))
        elif rec.rmid == RM_XACT_ID:
            step = Step(rec, *self.xact_redo(rec))
        elif not rec.blocks:
            step = Step(rec, [], "no page to change")      # RUNNING_XACTS and such
        else:
            raise NotImplementedError(f"redo for resource manager {rec.rmid}")
        self.steps.append(step)
        return step


class Result(NamedTuple):
    control: ControlFile
    redo: int                 # where replay started
    last: int                 # the start of the last record replayed
    end: int                  # where the next record would have started
    why: str                  # why that wasn't a record
    written: list             # tags the end-of-recovery checkpoint wrote


def recover(pool, control_bytes, get, seg_size, on_step=None):
    """Crash recovery over the files pool.smgr knows and the log get(pos, n)
    returns. on_step(recovery, step) is called after each record. An
    InvalidPage from a torn page propagates, as the server's startup
    process fails with FATAL."""
    control = read_control(control_bytes)
    assert control.crc_ok, "incorrect checksum in control file"
    # InitWalRecovery(): the checkpoint record, read where pg_control says
    ck = read_next_record(get, control.checkpoint, None, seg_size)
    assert ck.rmid == RM_XLOG_ID and ck.info & 0xF0 in (XLOG_CHECKPOINT_ONLINE,
                                                       XLOG_CHECKPOINT_SHUTDOWN)
    cp = CheckPoint.unpack(ck.main)
    redo = control.checkpoint_copy.redo
    assert cp.redo == redo <= control.checkpoint
    rec = read_next_record(get, redo, None, seg_size)
    if redo < control.checkpoint:
        assert rec.rmid == RM_XLOG_ID and rec.info & 0xF0 == XLOG_CHECKPOINT_REDO, \
            "unexpected record type found at redo point"
    r = Recovery(pool)
    last = None
    while True:
        try:
            step = r.apply(rec)
        except InvalidPage as e:       # the startup process stops: FATAL
            e.record = rec
            raise
        on_step and on_step(r, step)
        last = rec
        pos = next_start(rec.end, seg_size)
        try:
            rec = read_next_record(get, pos, last.start, seg_size)
        except InvalidRecord as e:
            why = str(e)
            break
    written = pool.buffer_sync(r.backend)      # the end-of-recovery checkpoint's writes
    r.result = Result(control, redo, last.start, pos, why, written)
    return r
