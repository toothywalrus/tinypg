"""The write-ahead log: records, LSNs, WAL pages, flushing
(src/backend/access/transam/xloginsert.c and xlog.c, access/xlogrecord.h,
access/xlog_internal.h).

A change to a page in a buffer is also described in a WAL record.
XLogInsert() builds the record (assemble() here), gives it a place in the
log and returns the position just past it, its end LSN, which the caller
stores in the page's pd_lsn. Before the page itself may be written, the log must be flushed at
least that far: the pool calls WAL.flush(pd_lsn) in flush_buffer().

An LSN is a byte position in the log. The log is cut into 8 KB pages, each
starting with a header (24 bytes, or 40 on the first page of a 16 MB
segment file); records are MAXALIGNed, follow each other with no gaps but
the page headers, and run on from one page to the next when they don't fit.

The first change to a page after a checkpoint's redo point logs an image
of the whole page (lesson 7), so that redo never has to trust a page that
may have been torn while it was being written.

What tinypg keeps: the WAL pages in a dict, the insert position, the
previous record's start (xl_prev), how far the log has been flushed, and
the redo pointer of the last checkpoint.
It has no WAL buffers to run out of, no insertion locks, no files.
"""

import struct
from typing import NamedTuple, Optional

from .crc32c import crc32c
from .page import maxalign

XLOG_BLCKSZ = 8192
XLOG_PAGE_MAGIC = 0xD122          # changes with every WAL format change
DEFAULT_SEGMENT_SIZE = 16 * 1024 * 1024

# XLogPageHeaderData, then XLogLongPageHeaderData's three extra fields
PAGE_HEADER = struct.Struct("<HHIQI4x")            # magic, info, tli, pageaddr, rem_len
LONG_EXTRA = struct.Struct("<QII")                 # sysid, seg_size, xlog_blcksz
SIZE_OF_SHORT_PHD = PAGE_HEADER.size               # 24
SIZE_OF_LONG_PHD = maxalign(PAGE_HEADER.size + LONG_EXTRA.size)   # 40
XLP_FIRST_IS_CONTRECORD = 0x0001
XLP_LONG_HEADER = 0x0002

# XLogRecord: xl_tot_len, xl_xid, xl_prev, xl_info, xl_rmid, 2 pad, xl_crc
RECORD_HEADER = struct.Struct("<IIQBBxxI")
SIZE_OF_XLOG_RECORD = RECORD_HEADER.size           # 24
CRC_OFFSET = 20                                    # offsetof(XLogRecord, xl_crc)

BLOCK_HEADER = struct.Struct("<BBH")               # id, fork_flags, data_length
RELFILELOCATOR = struct.Struct("<III")             # spcOid, dbOid, relNumber
BKPBLOCK_FORK_MASK = 0x0F
BKPBLOCK_HAS_IMAGE = 0x10
BKPBLOCK_HAS_DATA = 0x20
BKPBLOCK_WILL_INIT = 0x40
BKPBLOCK_SAME_REL = 0x80
XLR_BLOCK_ID_DATA_SHORT = 255
XLR_BLOCK_ID_DATA_LONG = 254

# XLogRecordBlockImageHeader: length, hole_offset, bimg_info
IMAGE_HEADER = struct.Struct("<HHB")
BKPIMAGE_HAS_HOLE = 0x01
BKPIMAGE_APPLY = 0x02
SIZE_OF_PAGE_HEADER_DATA = 24

RM_XLOG_ID, RM_XACT_ID, RM_HEAP_ID = 0, 1, 10
XLOG_CHECKPOINT_ONLINE = 0x10
XLOG_FPI_FOR_HINT = 0xA0
XLOG_CHECKPOINT_REDO = 0xE0
RMGR_NAMES = {0: "XLOG", 1: "Transaction", 2: "Storage", 3: "CLOG", 8: "Standby", 9: "Heap2",
              10: "Heap"}
XLOG_HEAP_INSERT = 0x00
XLOG_HEAP_INIT_PAGE = 0x80
XLH_INSERT_ALL_VISIBLE_CLEARED = 0x01
XLOG_XACT_COMMIT = 0x00

HEAP_INSERT = struct.Struct("<HB")                 # xl_heap_insert: offnum, flags
HEAP_HEADER = struct.Struct("<HHB")                # xl_heap_header: infomask2, infomask, hoff
SIZEOF_HEAP_TUPLE_HEADER = 23                      # the WAL keeps what follows it

# TimestampTz: microseconds since 2000-01-01 00:00:00 UTC
POSTGRES_EPOCH_UNIX = 946684800


def lsn_text(lsn):
    return f"{lsn >> 32:X}/{lsn & 0xFFFFFFFF:08X}"


def parse_lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


class BlockRef(NamedTuple):
    """A block registered with XLogRegisterBuffer() and the data registered
    for it with XLogRegisterBufData()."""
    id: int
    locator: tuple            # (spcOid, dbOid, relNumber)
    block: int
    data: bytes = b""
    fork: int = 0
    will_init: bool = False   # REGBUF_WILL_INIT: redo rebuilds the page from nothing
    page: Optional[bytes] = None   # the page as it is in the buffer, for an image
    standard: bool = True     # REGBUF_STANDARD: a hole between pd_lower and pd_upper


def page_lsn(page):
    """pd_lsn: two uint32s, the high half first."""
    hi, lo = struct.unpack_from("<II", page)
    return hi << 32 | lo


def page_image(page, standard):
    """The image of a page XLogRecordAssemble() would log: with a standard
    page, the bytes between pd_lower and pd_upper are left out."""
    hole_offset = hole_length = 0
    if standard:
        lower, upper = struct.unpack_from("<HH", page, 12)
        if lower >= SIZE_OF_PAGE_HEADER_DATA and lower < upper <= len(page):
            hole_offset, hole_length = lower, upper - lower
    image = bytes(page[:hole_offset]) + bytes(page[hole_offset + hole_length:])
    return image, hole_offset, hole_length


def assemble(rmid, info, xid, blocks=(), main=b"", redo_lsn=0, full_page_writes=True):
    """XLogRecordAssemble(): the record's bytes, with xl_prev and xl_crc
    still zero. First the fixed header, then a header for each block
    (BKPBLOCK_SAME_REL instead of a RelFileLocator when it is the previous
    block's relation), then the main data's length; after all the headers,
    each block's image and data in the same order, then the main data.

    A block whose page has not changed since the redo point (pd_lsn <=
    redo_lsn) is logged as an image of the whole page, and then its data is
    left out: the image already has the change. A page redo will build
    from nothing (will_init) needs no image."""
    heads, payload, prev = bytearray(), bytearray(), None
    for b in blocks:
        flags = b.fork
        if b.will_init:
            flags |= BKPBLOCK_WILL_INIT
        image = None
        if b.page is not None and full_page_writes and not b.will_init:
            if page_lsn(b.page) <= redo_lsn:
                image = page_image(b.page, b.standard)
        data = b"" if image else b.data
        if image:
            flags |= BKPBLOCK_HAS_IMAGE
        if data:
            flags |= BKPBLOCK_HAS_DATA
        same = prev is not None and prev == b.locator
        if same:
            flags |= BKPBLOCK_SAME_REL
        heads += BLOCK_HEADER.pack(b.id, flags, len(data))
        if image:
            img, hole_offset, hole_length = image
            bimg_info = BKPIMAGE_APPLY | (BKPIMAGE_HAS_HOLE if hole_length else 0)
            heads += IMAGE_HEADER.pack(len(img), hole_offset, bimg_info)
            payload += img
        if not same:
            heads += RELFILELOCATOR.pack(*b.locator)
        heads += struct.pack("<I", b.block)
        payload += data
        prev = b.locator
    if main:
        if len(main) > 255:
            heads += struct.pack("<BI", XLR_BLOCK_ID_DATA_LONG, len(main))
        else:
            heads += struct.pack("<BB", XLR_BLOCK_ID_DATA_SHORT, len(main))
        payload += main
    total = SIZE_OF_XLOG_RECORD + len(heads) + len(payload)
    return bytearray(RECORD_HEADER.pack(total, xid, 0, info, rmid, 0)) + heads + payload


def page_header_size(addr, seg_size=DEFAULT_SEGMENT_SIZE):
    return SIZE_OF_LONG_PHD if addr % seg_size == 0 else SIZE_OF_SHORT_PHD


class WAL:
    """The log from one position on: insert() places records, flush() is
    XLogFlush(). insert_lsn is where the next record will start (never on a
    page boundary: that is the page header's place) and prev_lsn the start
    of the record before it, both taken from a server when tinypg continues
    its log."""

    def __init__(self, insert_lsn, prev_lsn=0, tli=1, sysid=0,
                 seg_size=DEFAULT_SEGMENT_SIZE):
        assert insert_lsn % 8 == 0 and insert_lsn % XLOG_BLCKSZ != 0
        self.insert_lsn = insert_lsn
        self.prev_lsn = prev_lsn
        self.flushed = insert_lsn        # what came before is taken as flushed
        self.tli, self.sysid, self.seg_size = tli, sysid, seg_size
        self.redo_lsn = 0                # RedoRecPtr: the last checkpoint's redo point
        self.full_page_writes = True
        self.pages = {}                  # page address -> bytearray(XLOG_BLCKSZ)
        self.records = []                # (start, end, bytes) of each insert()
        self.trace = None                # a list, to note what happens

    def _page(self, addr):
        """AdvanceXLInsertBuffer(): a zeroed page with its header filled."""
        page = self.pages.get(addr)
        if page is None:
            page = self.pages[addr] = bytearray(XLOG_BLCKSZ)
            info = 0
            if addr % self.seg_size == 0:
                info |= XLP_LONG_HEADER
                LONG_EXTRA.pack_into(page, SIZE_OF_SHORT_PHD, self.sysid,
                                     self.seg_size, XLOG_BLCKSZ)
            PAGE_HEADER.pack_into(page, 0, XLOG_PAGE_MAGIC, info, self.tli, addr, 0)
        return page

    def insert(self, rec):
        """XLogInsertRecord(): fill in xl_prev, finish the CRC (the data
        after the header first, then the header up to xl_crc), and copy the
        record into place, page by page (CopyXLogRecordToWAL()). Returns
        (start, end): end is the MAXALIGNed position after the record,
        which is what XLogInsert() returns."""
        struct.pack_into("<Q", rec, 8, self.prev_lsn)
        struct.pack_into("<I", rec, CRC_OFFSET,
                         crc32c(rec[:CRC_OFFSET], crc32c(rec[SIZE_OF_XLOG_RECORD:])))
        return self.insert_raw(rec)

    def insert_raw(self, rec):
        """Place a finished record (xl_prev and CRC filled in): one of
        insert()'s, or one another process wrote, copied from a server."""
        start = self.insert_lsn
        assert struct.unpack_from("<Q", rec, 8)[0] == self.prev_lsn, "xl_prev does not chain"
        pos, done = start, 0
        while True:
            addr = pos - pos % XLOG_BLCKSZ
            page = self._page(addr)
            n = min(XLOG_BLCKSZ - pos % XLOG_BLCKSZ, len(rec) - done)
            page[pos - addr:pos - addr + n] = rec[done:done + n]
            done += n
            pos += n
            if done == len(rec):
                break
            # continued on the next page: its header says how much is left
            nxt = self._page(pos)
            info, = struct.unpack_from("<H", nxt, 2)
            struct.pack_into("<H", nxt, 2, info | XLP_FIRST_IS_CONTRECORD)
            struct.pack_into("<I", nxt, 16, len(rec) - done)
            pos += page_header_size(pos, self.seg_size)
        end = pos + (maxalign(len(rec)) - len(rec))       # zero padding
        self.prev_lsn = start
        self.insert_lsn = end
        if end % XLOG_BLCKSZ == 0:                         # the next record starts
            self.insert_lsn += page_header_size(end, self.seg_size)   # after a header
        self.records.append((start, end, bytes(rec)))
        if self.trace is not None:
            self.trace.append(("insert", start, end))
        return start, end

    def flush(self, lsn):
        """XLogFlush(): make sure the log is on disk at least up to lsn.
        tinypg flushes exactly that far (PostgreSQL may flush further)."""
        if lsn > self.flushed:
            self.flushed = lsn
            if self.trace is not None:
                self.trace.append(("flush", lsn))

    def read(self, start, end):
        """The log's bytes from start to end, page headers included."""
        out = bytearray()
        pos = start
        while pos < end:
            addr = pos - pos % XLOG_BLCKSZ
            n = min(addr + XLOG_BLCKSZ, end) - pos
            page = self.pages.get(addr) or bytes(XLOG_BLCKSZ)
            out += page[pos - addr:pos - addr + n]
            pos += n
        return bytes(out)


# ---- the records heapam.c and xact.c write ----

def log_heap_insert(wal, locator, blkno, offnum, tup, xid, init_page,
                    all_visible_cleared=False, page=None):
    """heap_insert()'s XLOG part: main data xl_heap_insert, block 0 the heap
    page, with xl_heap_header and the tuple after its 23-byte header as the
    block's data. The first and only tuple on a page makes it an INIT_PAGE
    record: redo builds the page afresh instead of reading it. page is the
    page in its buffer, the tuple already on it, for a full-page image.
    (PostgreSQL also registers the visibility map page as block 1 when it
    clears a bit there; tinypg has no visibility map.)"""
    info = XLOG_HEAP_INSERT | (XLOG_HEAP_INIT_PAGE if init_page else 0)
    flags = XLH_INSERT_ALL_VISIBLE_CLEARED if all_visible_cleared else 0
    infomask2, infomask, hoff = struct.unpack_from("<HHB", tup, 18)
    data = HEAP_HEADER.pack(infomask2, infomask, hoff) + bytes(tup[SIZEOF_HEAP_TUPLE_HEADER:])
    rec = assemble(RM_HEAP_ID, info, xid,
                   [BlockRef(0, tuple(locator), blkno, data, will_init=init_page,
                             page=page)],
                   HEAP_INSERT.pack(offnum, flags), wal.redo_lsn, wal.full_page_writes)
    return wal.insert(rec)


def log_hint(wal, locator, blkno, page, fork=0, standard=True, xid=0):
    """XLogSaveBufferForHint(): a hint bit (or another change that needn't
    be logged) is about to make a page dirty. If the page has not been
    logged since the redo point, log an image of it, XLOG_FPI_FOR_HINT, so
    that a torn write of it can be repaired. Returns (start, end) or None."""
    if page_lsn(page) > wal.redo_lsn:
        return None
    rec = assemble(RM_XLOG_ID, XLOG_FPI_FOR_HINT, xid,
                   [BlockRef(0, tuple(locator), blkno, fork=fork, page=bytes(page),
                             standard=standard)], b"", wal.redo_lsn, True)
    return wal.insert(rec)


def log_commit(wal, xid, commit_time):
    """RecordTransactionCommit() for a transaction that only inserted rows:
    an xl_xact_commit holding nothing but the commit time (no xinfo: no
    subtransactions, files, invalidations), then XLogFlush() up to its end,
    as synchronous_commit = on does."""
    start, end = wal.insert(assemble(RM_XACT_ID, XLOG_XACT_COMMIT, xid,
                                     main=struct.pack("<q", commit_time)))
    wal.flush(end)
    return start, end


# ---- reading ----

class Record(NamedTuple):
    start: int
    end: int
    tot_len: int
    xid: int
    prev: int
    info: int
    rmid: int
    crc: int
    crc_ok: bool
    blocks: list              # dicts: id, fork, flags, data_length, locator, block, image
    main: bytes
    raw: bytes
    pages_crossed: int


def _gather(get, pos, n, seg_size, tot=None):
    """n bytes of record from pos on, skipping page headers; with tot, the
    record's length, check that each page header says how much is left."""
    out, crossed = bytearray(), 0
    while len(out) < n:
        if pos % XLOG_BLCKSZ == 0:
            hdr = PAGE_HEADER.unpack(get(pos, SIZE_OF_SHORT_PHD))
            assert hdr[0] == XLOG_PAGE_MAGIC, f"no WAL page header at {lsn_text(pos)}"
            assert hdr[1] & XLP_FIRST_IS_CONTRECORD, \
                f"page at {lsn_text(pos)} does not continue the record"
            assert tot is None or hdr[4] == tot - len(out), \
                f"page at {lsn_text(pos)}: xlp_rem_len {hdr[4]}, {tot - len(out)} bytes left"
            pos += page_header_size(pos, seg_size)
            crossed += 1
        k = min(n - len(out), XLOG_BLCKSZ - pos % XLOG_BLCKSZ)
        out += get(pos, k)
        pos += k
    return bytes(out), pos, crossed


def decode(rec):
    """DecodeXLogRecord(), roughly: the block references and the main data."""
    tot, xid, prev, info, rmid, crc = RECORD_HEADER.unpack_from(rec, 0)
    pos, blocks, main_len, datatotal = SIZE_OF_XLOG_RECORD, [], 0, 0
    while tot - pos > datatotal:            # headers left before the data

        bid = rec[pos]
        if bid == XLR_BLOCK_ID_DATA_SHORT:
            main_len = rec[pos + 1]
            pos += 2
            break
        if bid == XLR_BLOCK_ID_DATA_LONG:
            main_len, = struct.unpack_from("<I", rec, pos + 1)
            pos += 5
            break
        assert bid <= 32, f"block id {bid}: tinypg reads block references and main data only"
        _, fork_flags, data_length = BLOCK_HEADER.unpack_from(rec, pos)
        pos += BLOCK_HEADER.size
        datatotal += data_length
        b = {"id": bid, "fork": fork_flags & BKPBLOCK_FORK_MASK,
             "flags": fork_flags & 0xF0, "data_length": data_length, "image": None}
        if fork_flags & BKPBLOCK_HAS_IMAGE:
            length, hole_offset, bimg_info = struct.unpack_from("<HHB", rec, pos)
            pos += 5
            b["image"] = {"length": length, "hole_offset": hole_offset, "bimg_info": bimg_info}
            datatotal += length
        if fork_flags & BKPBLOCK_SAME_REL:
            b["locator"] = blocks[-1]["locator"]
        else:
            b["locator"] = RELFILELOCATOR.unpack_from(rec, pos)
            pos += RELFILELOCATOR.size
        b["block"], = struct.unpack_from("<I", rec, pos)
        pos += 4
        blocks.append(b)
    for b in blocks:                         # the payload, in the same order
        if b["image"]:
            b["image_bytes"] = rec[pos:pos + b["image"]["length"]]
            pos += b["image"]["length"]
        b["data"] = rec[pos:pos + b["data_length"]]
        pos += b["data_length"]
    main = rec[pos:pos + main_len]
    return blocks, bytes(main)


def read_record(get, start, seg_size=DEFAULT_SEGMENT_SIZE):
    """The record at start, from get(pos, n), which returns log bytes:
    header and body gathered across pages, the CRC checked."""
    head, _, _ = _gather(get, start, SIZE_OF_XLOG_RECORD, seg_size)
    tot = struct.unpack_from("<I", head)[0]
    rec, pos, crossed = _gather(get, start, tot, seg_size, tot)
    tot, xid, prev, info, rmid, crc = RECORD_HEADER.unpack_from(rec, 0)
    ok = crc32c(rec[:CRC_OFFSET], crc32c(rec[SIZE_OF_XLOG_RECORD:])) == crc
    blocks, main = decode(rec)
    end = pos + (maxalign(tot) - tot)
    return Record(start, end, tot, xid, prev, info, rmid, crc, ok, blocks, main, rec, crossed)


class InvalidRecord(Exception):
    """XLogReadRecord() found no valid record where it looked. In crash
    recovery that is where the log ends. The messages are PostgreSQL's."""


RM_MAX_BUILTIN_ID = 21             # RM_LOGICALMSG_ID in 19
RM_MIN_CUSTOM_ID = 128


def read_next_record(get, start, prev, seg_size=DEFAULT_SEGMENT_SIZE):
    """XLogReadRecord() reading forward: the record at start, which must
    name prev as the record before it (prev None: a first read, at a
    position from elsewhere, where xl_prev need only be smaller). The page
    it starts on must have a WAL page header for its own address; the
    header is checked as ValidXLogRecordHeader() checks it, then the CRC.
    Raises InvalidRecord."""
    addr = start - start % XLOG_BLCKSZ
    magic, _, _, pageaddr, _ = PAGE_HEADER.unpack(get(addr, SIZE_OF_SHORT_PHD))
    if magic != XLOG_PAGE_MAGIC:
        raise InvalidRecord(f"invalid magic number {magic:04X} at {lsn_text(addr)}")
    if pageaddr != addr:
        raise InvalidRecord(f"unexpected pageaddr {lsn_text(pageaddr)} at {lsn_text(addr)}")
    tot, = struct.unpack("<I", get(start, 4))
    if tot < SIZE_OF_XLOG_RECORD:
        raise InvalidRecord(f"invalid record length at {lsn_text(start)}:"
                            f" expected at least {SIZE_OF_XLOG_RECORD}, got {tot}")
    try:
        r = read_record(get, start, seg_size)
    except AssertionError as e:        # a page it runs on to isn't its continuation
        raise InvalidRecord(str(e)) from None
    if not (r.rmid <= RM_MAX_BUILTIN_ID or r.rmid >= RM_MIN_CUSTOM_ID):
        raise InvalidRecord(f"invalid resource manager ID {r.rmid} at {lsn_text(start)}")
    if (r.prev != prev) if prev is not None else not r.prev < start:
        raise InvalidRecord(f"record with incorrect prev-link {lsn_text(r.prev)}"
                            f" at {lsn_text(start)}")
    if not r.crc_ok:
        raise InvalidRecord("incorrect resource manager data checksum in record at"
                            f" {lsn_text(start)}")
    return r


def next_start(end, seg_size=DEFAULT_SEGMENT_SIZE):
    """Where the record after one ending at end begins."""
    return end + page_header_size(end, seg_size) if end % XLOG_BLCKSZ == 0 else end


def unix_time(timestamptz):
    return POSTGRES_EPOCH_UNIX + timestamptz / 1e6
