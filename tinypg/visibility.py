"""Which row versions a snapshot sees, and hint bits (lesson 12).

HeapTupleSatisfiesMVCC() (heapam_visibility.c) decides from a version's
header, the reader's snapshot (lesson 11) and the commit log (lesson 9):
the version is visible if the transaction that made it (t_xmin) counts as
committed for the snapshot, and the one that deleted or replaced it
(t_xmax), if any, doesn't. A transaction's own changes are visible from
its next command on, by command id.

Asking the commit log costs a lookup, so the first reader that learns a
transaction's outcome writes it into the version's t_infomask: a hint bit,
XMIN_COMMITTED, XMIN_INVALID, XMAX_COMMITTED or XMAX_INVALID. That is a
change to the page made by a read. It is not WAL-logged, but it makes the
buffer dirty, and with checksums on the first such change after a
checkpoint logs the page whole (MarkBufferDirtyHint(), lesson 7).

Two limits on setting one (SetHintBitsExt()): nothing is set while the
reader's snapshot still counts the transaction as running, and a
"committed" hint waits until the commit record is flushed, unless the
page's own LSN is already past it (only an asynchronous commit can be in
that state).

Here: the infomask tests, satisfies_mvcc() branch by branch, and
scan_page(), which checks a page's tuples together as a sequential scan
does (HeapTupleSatisfiesMVCCBatch()) and then marks the buffer dirty once.

Left out: MultiXact xmax (row locks by several transactions), combo
command ids, HEAP_MOVED_* from pre-9.0 VACUUM FULL, and the other
HeapTupleSatisfies* functions (for updates, VACUUM, dirty reads).
"""

import struct
from typing import NamedTuple

from .clog import COMMITTED
from .page import LP_NORMAL
from .snapshot import xid_in_mvcc_snapshot
from .versions import (HEAP_COMBOCID, HEAP_LOCK_MASK, HEAP_MOVED, HEAP_XMAX_COMMITTED,
                       HEAP_XMAX_EXCL_LOCK, HEAP_XMAX_INVALID, HEAP_XMAX_IS_MULTI,
                       HEAP_XMAX_LOCK_ONLY, HEAP_XMIN_COMMITTED, HEAP_XMIN_INVALID)

HEAP_XMIN_FROZEN = HEAP_XMIN_COMMITTED | HEAP_XMIN_INVALID
INFOMASK_AT = 20            # offset of t_infomask in the tuple header


def xmin_committed(mask):
    return bool(mask & HEAP_XMIN_COMMITTED)


def xmin_invalid(mask):
    return mask & HEAP_XMIN_FROZEN == HEAP_XMIN_INVALID


def xmin_frozen(mask):
    return mask & HEAP_XMIN_FROZEN == HEAP_XMIN_FROZEN


def xmax_is_locked_only(mask):
    """HEAP_XMAX_IS_LOCKED_ONLY(): t_xmax only locks the row."""
    return bool(mask & HEAP_XMAX_LOCK_ONLY) or \
        mask & (HEAP_XMAX_IS_MULTI | HEAP_LOCK_MASK) == HEAP_XMAX_EXCL_LOCK


CLOG_XACTS_PER_LSN_GROUP = 32


class GroupLSNs:
    """The commit log's LSNs (clog.c): one per group of 32 xids, the end of
    the latest asynchronous commit in the group. A synchronous commit
    records none, since its record is flushed before it reports success.
    So an xid inherits the LSN of any later asynchronous commit next to it,
    and a hint about it waits for that flush too."""

    def __init__(self):
        self.lsn = {}

    def async_commit(self, xids, end):
        for x in xids:
            g = x // CLOG_XACTS_PER_LSN_GROUP
            self.lsn[g] = max(self.lsn.get(g, 0), end)

    def __call__(self, xid):
        """TransactionIdGetCommitLSN()."""
        return self.lsn.get(xid // CLOG_XACTS_PER_LSN_GROUP, 0)


class Reader(NamedTuple):
    """What a reading statement brings: its snapshot (with curcid), its own
    transaction's xids (is_current), the commit log's answer (status(xid)
    -> COMMITTED, ABORTED, ...), and for the commit-LSN rule, where an
    asynchronous commit's record ends (commit_lsn(xid), 0 if not known)
    and how far the WAL is flushed."""
    snapshot: object
    is_current: object
    status: object
    topmost: object = None
    commit_lsn: object = lambda xid: 0
    flushed: int = 0

    def in_snapshot(self, xid):
        return xid_in_mvcc_snapshot(xid, self.snapshot, self.topmost)

    def did_commit(self, xid):
        """TransactionIdDidCommit(); a sub-committed xid counts as its
        parent's outcome, which the caller's status() resolves."""
        return self.status(xid) == COMMITTED


class Hints:
    """The hint bits one call wants to set, and the rule that may refuse
    them. A refused hint is simply not set; a later reader tries again."""

    def __init__(self, reader, page_lsn, permanent=True):
        self.reader = reader
        self.page_lsn = page_lsn
        self.permanent = permanent
        self.set = 0            # bits to OR into t_infomask
        self.refused = []

    def want(self, bit, xid=0):
        """SetHintBitsExt(): xid is the committed transaction a
        *_COMMITTED hint is about, 0 for the others."""
        if xid and self.permanent:
            lsn = self.reader.commit_lsn(xid)
            if lsn > self.reader.flushed and self.page_lsn < lsn:
                self.refused.append((bit, xid))
                return
        self.set |= bit


def satisfies_mvcc(h, reader, hints):
    """HeapTupleSatisfiesMVCC(): (visible, which case decided). h is the
    header as read_header() returns it; hints collects the hint bits."""
    mask, xmin, xmax, cid = h["infomask"], h["xmin"], h["xmax"], h["cid"]
    snap = reader.snapshot
    if mask & (HEAP_MOVED | HEAP_COMBOCID):
        raise NotImplementedError("HEAP_MOVED and combo command ids")
    if not xmin_committed(mask):
        if xmin_invalid(mask):
            return False, "xmin aborted (hint)"
        if reader.is_current(xmin):
            if cid >= snap.curcid:
                return False, "own insert, this command or later"
            if mask & HEAP_XMAX_INVALID or xmax_is_locked_only(mask):
                return True, "own insert"
            if mask & HEAP_XMAX_IS_MULTI:
                raise NotImplementedError("MultiXact xmax")
            if not reader.is_current(xmax):
                hints.want(HEAP_XMAX_INVALID)
                return True, "own insert, deleter subtransaction aborted"
            if cid >= snap.curcid:             # cmax, no combo ids here
                return True, "own insert and delete, delete not yet seen"
            return False, "own insert and delete"
        if reader.in_snapshot(xmin):
            return False, "xmin running for the snapshot"
        if reader.did_commit(xmin):
            hints.want(HEAP_XMIN_COMMITTED, xmin)
        else:
            hints.want(HEAP_XMIN_INVALID)
            return False, "xmin aborted"
    elif not xmin_frozen(mask) and reader.in_snapshot(xmin):
        return False, "xmin committed (hint), but running for the snapshot"

    # by here, the inserting transaction has committed
    if mask & HEAP_XMAX_INVALID:
        return True, "xmin committed, no xmax"
    if xmax_is_locked_only(mask):
        return True, "xmin committed, xmax only a lock"
    if mask & HEAP_XMAX_IS_MULTI:
        raise NotImplementedError("MultiXact xmax")
    if not mask & HEAP_XMAX_COMMITTED:
        if reader.is_current(xmax):
            if cid >= snap.curcid:
                return True, "own delete, this command or later"
            return False, "own delete"
        if reader.in_snapshot(xmax):
            return True, "xmax running for the snapshot"
        if not reader.did_commit(xmax):
            hints.want(HEAP_XMAX_INVALID)
            return True, "xmax aborted"
        hints.want(HEAP_XMAX_COMMITTED, xmax)
        return False, "xmax committed"
    if reader.in_snapshot(xmax):
        return True, "xmax committed (hint), but running for the snapshot"
    return False, "xmax committed (hint)"


def scan_page(page, reader, permanent=True):
    """A sequential scan's look at one page (page_collect_tuples() and
    HeapTupleSatisfiesMVCCBatch()): every normal line pointer's tuple
    checked against reader, the hint bits each check allows written into
    the page. Returns (visible offsets, {offset: (case, bits set, bits
    refused)}, whether any bit changed). A caller with a buffer marks it
    dirty once if one did: BufferFinishSetHintBits(), MarkBufferDirtyHint()."""
    from .heaptuple import SIZEOF_HEAP_TUPLE_HEADER, read_header
    page_lsn = page.header().lsn
    visible, cases, changed = [], {}, False
    for off in range(1, page.max_offset() + 1):
        lp = page.item_id(off)
        if lp.flags != LP_NORMAL:
            continue
        h = read_header(page.data[lp.off:lp.off + SIZEOF_HEAP_TUPLE_HEADER])
        hints = Hints(reader, page_lsn, permanent)
        ok, case = satisfies_mvcc(h, reader, hints)
        new = h["infomask"] | hints.set
        if new != h["infomask"]:
            struct.pack_into("<H", page.data, lp.off + INFOMASK_AT, new)
            changed = True
        cases[off] = (case, new & ~h["infomask"], [b for b, _ in hints.refused])
        if ok:
            visible.append(off)
    return visible, cases, changed


def scan_buffer(backend, buf_id, reader):
    """scan_page() on a buffer the way heap_prepare_pagescan() holds it: a
    share lock, upgraded to share-exclusive for the hint bits
    (BufferBeginSetHintBits()), and the buffer marked dirty once
    (BufferFinishSetHintBits(), MarkBufferDirtyHint()), which may log the
    page whole. Returns scan_page()'s answer and the logged record's
    (start, end), or None."""
    from .bufmgr import SHARE_EXCLUSIVE
    backend.lock(buf_id, SHARE_EXCLUSIVE)
    visible, cases, changed = scan_page(backend.page(buf_id), reader)
    logged = backend.mark_dirty_hint(buf_id) if changed else None
    backend.unlock(buf_id)
    return (visible, cases, changed), logged
