"""Snapshots: which transactions a statement treats as finished (lesson 11).

An MVCC snapshot is three things, taken from the proc array, the list of
running backends, by GetSnapshotData() (procarray.c):

    xmax   latestCompletedXid + 1: every xid from here on counts as running
    xmin   the oldest xid still running (this backend's own included); every
           xid before it counts as finished
    xip    the other backends' running xids between the two

and, for subtransactions, subxip (the xids each backend caches, up to 64)
and suboverflowed (some backend had more: look in pg_subtrans).
XidInMVCCSnapshot() (snapmgr.c) asks "was this xid running when the
snapshot was taken?" from those alone. Whether a finished xid committed is
the commit log's answer (lesson 9).

When a snapshot is taken is the isolation level's business
(GetTransactionSnapshot()): READ COMMITTED takes one for every statement,
REPEATABLE READ takes one at the transaction's first statement and keeps it.

Here: Snapshot, ProcArray (GetSnapshotData(), ProcArrayEndTransaction()),
xid_in_mvcc_snapshot(), and Backend, a session that runs transactions
against them, with xids from clog.py's Transaction.

Left out: hot standby snapshots (taken during recovery), the
GlobalVis horizons GetSnapshotData() also updates (lesson 13),
GetSnapshotDataReuse(), SERIALIZABLE (predicate locks), exported and
historic snapshots, command ids beyond a counter, and the group clearing of
xids at commit.
"""

from typing import NamedTuple

from .clog import (ABORTED, COMMITTED, FIRST_NORMAL_XID, INVALID_XID, Clog, Transaction,
                   XidGen, page_of)

PGPROC_MAX_CACHED_SUBXIDS = 64


def xid_is_normal(xid):
    return xid >= FIRST_NORMAL_XID


def xid_precedes(a, b):
    """TransactionIdPrecedes(): a is older than b, modulo 2^32 for normal
    xids (lesson 16 has why), plainly otherwise."""
    if not xid_is_normal(a) or not xid_is_normal(b):
        return a < b
    return ((a - b) & 0xFFFFFFFF) >= 0x80000000


def xid_advance(xid):
    """TransactionIdAdvance(): the next xid, skipping the special ones."""
    xid = (xid + 1) & 0xFFFFFFFF
    return xid if xid >= FIRST_NORMAL_XID else FIRST_NORMAL_XID


def newest(xids):
    """The newest of xids, by xid_precedes()."""
    out = xids[0]
    for x in xids[1:]:
        if xid_precedes(out, x):
            out = x
    return out


class Snapshot(NamedTuple):
    xmin: int
    xmax: int
    xip: tuple
    subxip: tuple = ()
    suboverflowed: bool = False
    curcid: int = 0

    def text(self):
        """What pg_current_snapshot() prints: xmin:xmax:xip, the top-level
        xids only, in order."""
        return f"{self.xmin}:{self.xmax}:" + ",".join(map(str, sorted(self.xip)))


class Proc:
    """A backend's entry in the proc array: the xid it advertises, the xmin
    it holds back, and its cache of subtransaction xids."""

    def __init__(self, name):
        self.name = name
        self.xid = INVALID_XID
        self.xmin = INVALID_XID
        self.subxids = []
        self.overflowed = False


class ProcArray:
    def __init__(self, latest_completed):
        self.procs = []
        self.latest_completed = latest_completed

    def add(self, proc):
        self.procs.append(proc)
        return proc

    def get_snapshot_data(self, me, curcid=0):
        """GetSnapshotData() for backend me, outside recovery."""
        xmax = xid_advance(self.latest_completed)
        xmin = xmax
        if xid_is_normal(me.xid) and xid_precedes(me.xid, xmin):
            xmin = me.xid                       # our own xid counts for xmin only
        xip, subxip, suboverflowed = [], [], False
        for proc in self.procs:
            xid = proc.xid
            if xid == INVALID_XID or proc is me:
                continue
            if not xid_precedes(xid, xmax):     # treated as running anyway
                continue
            if xid_precedes(xid, xmin):
                xmin = xid
            xip.append(xid)
            if not suboverflowed:
                if proc.overflowed:
                    suboverflowed = True
                else:
                    subxip.extend(proc.subxids)
        if me.xmin == INVALID_XID:
            me.xmin = xmin
        return Snapshot(xmin, xmax, tuple(xip), tuple(subxip), suboverflowed, curcid)

    def end_transaction(self, proc, latest_xid):
        """ProcArrayEndTransaction(): the backend stops advertising its xid
        and xmin; latestCompletedXid moves up to latest_xid if that is
        newer (MaintainLatestCompletedXid())."""
        proc.xid = INVALID_XID
        proc.xmin = INVALID_XID
        proc.subxids = []
        proc.overflowed = False
        if latest_xid != INVALID_XID and xid_precedes(self.latest_completed, latest_xid):
            self.latest_completed = latest_xid


def xid_in_mvcc_snapshot(xid, snap, topmost=None):
    """XidInMVCCSnapshot(): was xid running when snap was taken? topmost(xid)
    is SubTransGetTopmostTransaction(), needed only for an overflowed
    snapshot. Like PostgreSQL's, it says nothing about the backend's own
    xids, which no snapshot lists: check those first."""
    if xid_precedes(xid, snap.xmin):
        return False
    if not xid_precedes(xid, snap.xmax):
        return True
    if not snap.suboverflowed:
        if xid in snap.subxip:
            return True
    else:
        xid = topmost(xid)
        if xid_precedes(xid, snap.xmin):
            return False
    return xid in snap.xip


class Subtrans:
    """pg_subtrans, as a dict: a subtransaction's xid -> its parent's."""

    def __init__(self):
        self.parent = {}

    def topmost(self, xid, transaction_xmin=0):
        """SubTransGetTopmostTransaction(): follow parents up; stop at an xid
        older than transaction_xmin, whose parent may be gone."""
        prev = xid
        while xid != INVALID_XID:
            prev = xid
            if transaction_xmin and xid_precedes(xid, transaction_xmin):
                break
            xid = self.parent.get(xid, INVALID_XID)
        return prev


READ_COMMITTED, REPEATABLE_READ = "read committed", "repeatable read"


class Backend:
    """One session. begin() starts a transaction block; a statement outside
    one runs in a transaction of its own, as psql's autocommit does.

    statement() is what each statement does first: GetTransactionSnapshot().
    end_statement() is what happens when it is done with the snapshot:
    SnapshotResetXmin(), which in READ COMMITTED leaves the backend holding
    no xmin between statements; REPEATABLE READ keeps its first snapshot
    registered, and its xmin with it."""

    def __init__(self, name, procarray, gen, subtrans):
        self.name = name
        self.procs = procarray
        self.gen = gen
        self.subtrans = subtrans
        self.proc = procarray.add(Proc(name))
        self.tx = None
        self.block = False
        self.isolation = READ_COMMITTED
        self.snapshot = None            # the last one statement() returned
        self.first_snapshot_set = False
        self.live = []                  # xids assigned and not rolled back
        self.curcid = 0
        self.wrote = False
        self.last_latest = INVALID_XID  # the newest xid of the last transaction

    # -- transactions --

    def begin(self, isolation=READ_COMMITTED):
        assert self.tx is None, "already in a transaction"
        self.tx = Transaction(self.gen)
        self.isolation = isolation
        self.first_snapshot_set = False
        self.live = []
        self.curcid = 0

    def _implicit(self):
        if self.tx is None:
            self.begin()
            return True
        return False

    def statement(self):
        """GetTransactionSnapshot() for the next statement. Its curcid is
        the command id the statement runs as (SnapshotSetCommandId() keeps
        a REPEATABLE READ snapshot's up to date)."""
        if not self.first_snapshot_set:
            self.snapshot = self.procs.get_snapshot_data(self.proc, self.curcid)
            self.first_snapshot_set = True
        elif self.isolation == READ_COMMITTED:
            self.snapshot = self.procs.get_snapshot_data(self.proc, self.curcid)
        self.snapshot = self.snapshot._replace(curcid=self.curcid)
        self.wrote = False
        return self.snapshot

    def end_statement(self):
        """SnapshotResetXmin() once the statement's snapshot is popped, and
        CommandCounterIncrement(), which moves to the next command id only
        if this one was used. PostgreSQL marks it used when a writing
        statement starts (INSERT, UPDATE, DELETE, MERGE, SELECT FOR UPDATE),
        even if it changes no row; tinypg's statements that write always
        do, so here "used" is "wrote"."""
        if self.isolation == READ_COMMITTED:
            self.proc.xmin = INVALID_XID
        if self.wrote:
            self.curcid += 1

    def write(self):
        """A statement that changes a table takes an xid if this
        (sub)transaction has none: AssignTransactionId(), parents first. A
        subtransaction's xid goes into the proc's cache, or overflows it,
        and into pg_subtrans. Returns the xid the row gets."""
        before = [bool(lv.xid) for lv in self.tx.stack]
        xid = self.tx.write()
        self.wrote = True
        for i, lv in enumerate(self.tx.stack):
            if before[i] or not lv.xid:
                continue
            new = lv.xid[0]
            self.live.append(new)
            if i == 0:
                self.proc.xid = new
            else:
                self.subtrans.parent[new] = self.tx.stack[i - 1].xid[0]
                if len(self.proc.subxids) < PGPROC_MAX_CACHED_SUBXIDS:
                    self.proc.subxids.append(new)
                else:
                    self.proc.overflowed = True
        return xid

    def savepoint(self, name):
        self.tx.savepoint(name)

    def release(self, name):
        self.tx.release(name)

    def rollback_to(self, name):
        """ROLLBACK TO: the aborted subtransactions' xids leave the cache
        (XidCacheRemoveRunningXids()), and latestCompletedXid may move."""
        i = self.tx._find(name)
        gone = [x for lv in self.tx.stack[i:] for x in lv.xid + lv.children]
        self.tx.rollback_to(name)
        if gone:
            self.live = [x for x in self.live if x not in gone]
            self.proc.subxids = [x for x in self.proc.subxids if x not in gone]
            latest = newest(gone)
            if xid_precedes(self.procs.latest_completed, latest):
                self.procs.latest_completed = latest

    def _latest(self):
        """TransactionIdLatest() of the transaction's xids."""
        return newest(self.live) if self.live else INVALID_XID

    def commit(self):
        latest = self.last_latest = self._latest()
        self.tx.commit()
        self.procs.end_transaction(self.proc, latest)
        self._done()

    def rollback(self):
        latest = self.last_latest = self._latest()
        self.tx.rollback()
        self.procs.end_transaction(self.proc, latest)
        self._done()

    def _done(self):
        self.tx = None
        self.first_snapshot_set = False
        self.live = []

    def is_current(self, xid):
        """TransactionIdIsCurrentTransactionId(): one of this transaction's
        xids that hasn't been rolled back."""
        return xid in self.live

    # -- one whole statement, the way psql sends them --

    def run(self, kind):
        """Run a statement: kind "read" takes a snapshot and returns it,
        "write" also takes an xid and returns (snapshot, xid). Outside a
        transaction block the statement is a transaction of its own.
        (A statement that writes and reads, as one with a data-modifying
        WITH does, is "write": its read uses the same snapshot.)"""
        implicit = self._implicit()
        snap = self.statement()
        result = snap if kind == "read" else (snap, self.write())
        self.end_statement()
        if implicit:
            self.commit()
        return result


def new_world(next_xid):
    """A proc array, an xid counter and a commit log starting at next_xid,
    with every earlier transaction finished."""
    clog = Clog()
    clog.zero_page(page_of(next_xid))
    gen = XidGen(next_xid, clog)
    procs = ProcArray((next_xid - 1) & 0xFFFFFFFF)
    return procs, gen, Subtrans()


def row_visible(xmin, backend, snap, clog, topmost=None):
    """Whether a version nobody deleted is visible to snap: inserted by this
    transaction (in an earlier statement), or by one the snapshot counts as
    finished and the commit log says committed. Lesson 12 has the whole
    rule; this is its xmin half."""
    if backend.is_current(xmin):
        return True
    if xid_in_mvcc_snapshot(xmin, snap, topmost):
        return False
    return clog.get(xmin) == COMMITTED


__all__ = ["Snapshot", "ProcArray", "Proc", "Backend", "Subtrans", "xid_in_mvcc_snapshot",
           "xid_precedes", "new_world", "row_visible", "READ_COMMITTED", "REPEATABLE_READ",
           "ABORTED", "COMMITTED"]
