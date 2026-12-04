"""Transaction IDs and the commit log (lesson 9).

PostgreSQL gives a transaction an xid only when it first needs one, and
records how each one ended in pg_xact (once called the commit log, CLOG):
two bits per xid, four xids to a byte, the lowest-numbered in the
byte's lowest two bits. 8192-byte pages hold 32768 xids each; a segment
file of 32 pages is named by its number in four hexadecimal digits
(clog.c, slru.c).

    00  in progress (or never finished: nothing was written)
    01  committed
    10  aborted
    11  sub-committed: a subtransaction whose parent's commit is half done

Here:
  Clog            the pages, read from and written to segment files
  XidGen          the next-xid counter, GetNewTransactionId(), ExtendCLOG()
  Transaction     lazy xid assignment, savepoints, commit and abort, as
                  xact.c does them, writing commit and abort records
  parse_xact      the subtransactions in a commit or abort record

Left out: the SLRU buffer pool and its banks, the group LSNs that keep an
asynchronous commit's status from reaching disk before its WAL record,
group commit of the status bits, pg_subtrans, truncation of old segments,
two-phase commit, and wraparound protection.
"""

import struct
from typing import NamedTuple

from .wal import RM_XACT_ID, next_start, read_next_record

BLCKSZ = 8192
CLOG_BITS_PER_XACT = 2
CLOG_XACTS_PER_BYTE = 4
CLOG_XACTS_PER_PAGE = BLCKSZ * CLOG_XACTS_PER_BYTE       # 32768
SLRU_PAGES_PER_SEGMENT = 32

IN_PROGRESS, COMMITTED, ABORTED, SUB_COMMITTED = 0, 1, 2, 3
STATUS_NAMES = {IN_PROGRESS: "in progress", COMMITTED: "committed", ABORTED: "aborted",
                SUB_COMMITTED: "sub-committed"}

INVALID_XID, BOOTSTRAP_XID, FROZEN_XID, FIRST_NORMAL_XID = 0, 1, 2, 3

RM_CLOG_ID = 3
CLOG_ZEROPAGE = 0x00
XLOG_XACT_COMMIT, XLOG_XACT_ABORT = 0x00, 0x20
XLOG_XACT_OPMASK, XLOG_XACT_HAS_INFO = 0x70, 0x80
XACT_XINFO_HAS_DBINFO, XACT_XINFO_HAS_SUBXACTS = 1 << 0, 1 << 1


def page_of(xid):
    """TransactionIdToPage()."""
    return xid // CLOG_XACTS_PER_PAGE


def place(xid):
    """Where xid's two bits are: (page, byte in the page, bit shift)."""
    index = xid % CLOG_XACTS_PER_PAGE
    return (page_of(xid), index // CLOG_XACTS_PER_BYTE,
            (xid % CLOG_XACTS_PER_BYTE) * CLOG_BITS_PER_XACT)


def segment_name(segno):
    """SlruFileName() without long segment names, as pg_xact has."""
    return f"{segno:04X}"


class Clog:
    """The commit log's pages, page number -> bytearray. on_set(xid, old,
    new), if given, is told about every change of two bits."""

    def __init__(self, on_set=None):
        self.pages = {}
        self.on_set = on_set

    @classmethod
    def from_segments(cls, segments):
        """segments: {segment number: the file's bytes}."""
        clog = cls()
        for segno, data in segments.items():
            assert len(data) % BLCKSZ == 0, "a segment file holds whole pages"
            for i in range(len(data) // BLCKSZ):
                clog.pages[segno * SLRU_PAGES_PER_SEGMENT + i] = bytearray(
                    data[i * BLCKSZ:(i + 1) * BLCKSZ])
        return clog

    def segment(self, segno):
        """The bytes a segment file holds: its pages up to the last one
        present, as the SLRU writes them."""
        first = segno * SLRU_PAGES_PER_SEGMENT
        have = [p for p in self.pages if first <= p < first + SLRU_PAGES_PER_SEGMENT]
        out = bytearray()
        for p in range(first, max(have) + 1 if have else first):
            out += self.pages.get(p, bytes(BLCKSZ))
        return bytes(out)

    def zero_page(self, pageno):
        """SimpleLruZeroPage(): a new page, every xid on it in progress."""
        self.pages[pageno] = bytearray(BLCKSZ)

    def get(self, xid):
        """TransactionIdGetStatus()."""
        pageno, byteno, shift = place(xid)
        return (self.pages[pageno][byteno] >> shift) & 0b11

    def set_bits(self, xid, status):
        """TransactionIdSetStatusBit(): only from in progress, or from
        sub-committed to a final status (outside recovery)."""
        pageno, byteno, shift = place(xid)
        page = self.pages[pageno]
        cur = (page[byteno] >> shift) & 0b11
        assert cur in (IN_PROGRESS, status) or (cur == SUB_COMMITTED and status != IN_PROGRESS), \
            f"xid {xid}: {STATUS_NAMES[cur]} -> {STATUS_NAMES[status]}"
        page[byteno] = page[byteno] & ~(0b11 << shift) | status << shift
        if self.on_set:
            self.on_set(xid, cur, status)

    def set_tree_status(self, xid, subxids, status):
        """TransactionIdSetTreeStatus(): xid and its committed
        subtransactions. For a commit, subtransactions on other pages than
        xid's are first marked sub-committed. Then on xid's page
        (TransactionIdSetPageStatusInternal()): for a commit its
        subtransactions sub-committed, then xid, then its subtransactions
        with the final status. Then the other pages' subtransactions."""
        assert status in (COMMITTED, ABORTED)
        same = [s for s in subxids if page_of(s) == page_of(xid)]
        other = [s for s in subxids if page_of(s) != page_of(xid)]
        if status == COMMITTED:
            for s in other:
                self.set_bits(s, SUB_COMMITTED)
            for s in same:
                self.set_bits(s, SUB_COMMITTED)
        self.set_bits(xid, status)
        for s in same + other:
            self.set_bits(s, status)


class XidGen:
    """TransamVariables->nextXid and GetNewTransactionId(). log(rmid,
    info, xid, main), if given, receives the CLOG_ZEROPAGE records (xid 0:
    they belong to no transaction)."""

    def __init__(self, next_xid, clog, log=None):
        self.next_full = next_xid          # FullTransactionId: epoch << 32 | xid
        self.clog = clog
        self.log = log

    @property
    def next_xid(self):
        return self.next_full & 0xFFFFFFFF

    def extend_clog(self, xid):
        """ExtendCLOG(): work only for the first xid of a page."""
        if xid % CLOG_XACTS_PER_PAGE != 0 and xid != FIRST_NORMAL_XID:
            return
        pageno = page_of(xid)
        self.clog.zero_page(pageno)
        if self.log:
            self.log(RM_CLOG_ID, CLOG_ZEROPAGE, 0, struct.pack("<q", pageno))

    def get_new_xid(self):
        xid = self.next_xid
        self.extend_clog(xid)
        # FullTransactionIdAdvance(): skip the special xids after wraparound
        self.next_full += 1
        while self.next_xid < FIRST_NORMAL_XID:
            self.next_full += 1
        return xid


class _Level(NamedTuple):
    name: str                 # savepoint name; None at the top
    xid: list                 # [xid] once assigned, else []
    children: list            # committed subtransactions' xids


class Transaction:
    """One session's transaction, as xact.c runs it: no xid until write()
    asks for one, a subtransaction per savepoint, the parent's xid assigned
    before a child's. log(rmid, info, xid, main) receives the commit and
    abort records, without commit times (xact_time is 0)."""

    def __init__(self, gen, log=None):
        self.gen = gen
        self.log = log
        self.stack = [_Level(None, [], [])]

    def _assign(self):
        """AssignTransactionId() for the innermost level, after giving each
        level above it that has none an xid, outermost first."""
        for lv in self.stack:
            if not lv.xid:
                lv.xid.append(self.gen.get_new_xid())

    def current_xid_if_assigned(self):
        """pg_current_xact_id_if_assigned(): the top level's."""
        return self.stack[0].xid[0] if self.stack[0].xid else None

    def write(self):
        """What a change to a table does first: GetCurrentTransactionId().
        Returns the xid the new row version's xmin gets."""
        if not self.stack[-1].xid:
            self._assign()
        return self.stack[-1].xid[0]

    def savepoint(self, name):
        self.stack.append(_Level(name, [], []))

    def _find(self, name):
        return max(i for i, lv in enumerate(self.stack) if lv.name == name)

    def release(self, name):
        """RELEASE: the savepoint and everything after it commit into their
        parent (AtSubCommit_childXids()); nothing is written."""
        i = self._find(name)
        while len(self.stack) > i:
            lv = self.stack.pop()
            self.stack[-1].children.extend(lv.xid + lv.children)

    def rollback_to(self, name):
        """ROLLBACK TO: every subtransaction from the savepoint on aborts
        (an abort record each, for those with an xid: RecordTransactionAbort
        with isSubXact), then the savepoint starts again, without an xid."""
        i = self._find(name)
        while len(self.stack) > i:
            lv = self.stack.pop()
            if lv.xid:
                self._abort(lv.xid[0], lv.children)
        self.stack.append(_Level(name, [], []))

    def _record(self, info, xid, subxids):
        if not self.log:
            return
        main = struct.pack("<q", 0)
        if subxids:
            info |= XLOG_XACT_HAS_INFO
            main += struct.pack("<Ii", XACT_XINFO_HAS_SUBXACTS, len(subxids))
            main += struct.pack(f"<{len(subxids)}I", *subxids)
        self.log(RM_XACT_ID, info, xid, main)

    def _abort(self, xid, children):
        self._record(XLOG_XACT_ABORT, xid, children)
        self.gen.clog.set_tree_status(xid, children, ABORTED)

    def commit(self):
        """COMMIT: open savepoints are released into the top level, then
        RecordTransactionCommit(): with no xid, nothing is written at all."""
        while len(self.stack) > 1:
            lv = self.stack.pop()
            self.stack[-1].children.extend(lv.xid + lv.children)
        top = self.stack[0]
        if top.xid:
            self._record(XLOG_XACT_COMMIT, top.xid[0], top.children)
            self.gen.clog.set_tree_status(top.xid[0], top.children, COMMITTED)
        self.stack = None

    def rollback(self):
        """ROLLBACK (or the session ending): each open subtransaction
        aborts, innermost first, then the top level."""
        while len(self.stack) > 1:
            lv = self.stack.pop()
            if lv.xid:
                self._abort(lv.xid[0], lv.children)
        top = self.stack[0]
        if top.xid:
            self._abort(top.xid[0], top.children)
        self.stack = None


def parse_xact(info, main):
    """ParseCommitRecord() / ParseAbortRecord(), as far as tinypg needs:
    (commit or abort, the subtransactions' xids)."""
    op = info & XLOG_XACT_OPMASK
    assert op in (XLOG_XACT_COMMIT, XLOG_XACT_ABORT), f"xact record 0x{info:02X}"
    pos, xinfo, subxids = 8, 0, []                    # xact_time
    if info & XLOG_XACT_HAS_INFO:
        (xinfo,) = struct.unpack_from("<I", main, pos)
        pos += 4
    if xinfo & XACT_XINFO_HAS_DBINFO:
        pos += 8                                      # dbId, tsId
    if xinfo & XACT_XINFO_HAS_SUBXACTS:
        (n,) = struct.unpack_from("<i", main, pos)
        subxids = list(struct.unpack_from(f"<{n}I", main, pos + 4))
    return (COMMITTED if op == XLOG_XACT_COMMIT else ABORTED), subxids


# ---- redo ----

def xact_redo(clog, rec):
    """xact_redo() for a commit or abort: TransactionIdCommitTree() or
    TransactionIdAbortTree() for the record's xid and the subtransactions
    it lists. Returns what changed, in words."""
    status, subxids = parse_xact(rec.info, rec.main)
    clog.set_tree_status(rec.xid, subxids, status)
    also = f" with subtransaction{'s' * (len(subxids) > 1)} " + \
        ", ".join(map(str, subxids)) if subxids else ""
    return f"xid {rec.xid}{also}: {STATUS_NAMES[status]}"


def clog_redo(clog, rec):
    """clog_redo() for CLOG_ZEROPAGE: the page, zeroed."""
    assert rec.info & 0xF0 == CLOG_ZEROPAGE, "only ZEROPAGE"
    (pageno,) = struct.unpack("<q", rec.main)
    clog.zero_page(pageno)
    return f"page {pageno} zeroed"


def replay(clog, get, start, end, seg_size, on_record=None):
    """Read the WAL from start and apply its commit, abort and ZEROPAGE
    records to clog, up to the first record at or past end. on_record(rec,
    text) is told about each record applied."""
    rec, prev = read_next_record(get, start, None, seg_size), None
    while rec.start < end:
        text = None
        if rec.rmid == RM_XACT_ID:
            text = xact_redo(clog, rec)
        elif rec.rmid == RM_CLOG_ID:
            text = clog_redo(clog, rec)
        if text and on_record:
            on_record(rec, text)
        prev = rec
        rec = read_next_record(get, next_start(rec.end, seg_size), prev.start, seg_size)
