"""Shared buffers: a fixed array of BLCKSZ-byte buffers in which every page
is read and changed (src/backend/storage/buffer/, buf_internals.h).

Three structures, as in PostgreSQL 19:

- the buffer blocks: NBuffers pages of memory;
- the buffer descriptors: one per block, with the tag of the page it holds
  (tablespace, database, relfilenode, fork, block number) and a 64-bit
  state word packing the pin count, the usage count, the flags and the
  content lock;
- the buffer table: a hash table from tag to buffer number.

A backend pins a buffer before it looks at it (the pin keeps the page from
being replaced) and takes the content lock in share, share-exclusive or
exclusive mode before it reads or changes the page. When a page is not in
the pool, the clock sweep picks a victim: the hand moves around the
descriptors, lowering every unpinned buffer's usage count, and stops at the
first one that is unpinned and at zero. A dirty victim is written first.

tinypg is one process, so "another backend" is another Backend object in
the same process: a lock that would make a backend wait raises WouldWait
instead, since nothing could ever release it. What tinypg leaves out: the
buffer mapping partitions and their LWLocks, the buffer header spinlock
(BM_LOCKED), asynchronous I/O and read streams, buffer access strategy
rings, the background writer, and local buffers for temporary tables.
"""

import os
from typing import NamedTuple

from .checksum import page_set_checksum
from .page import BLCKSZ, Page

# ---- the state word (buf_internals.h) ----
BUF_REFCOUNT_BITS = 18
BUF_USAGECOUNT_BITS = 4
BUF_FLAG_BITS = 12
BUF_REFCOUNT_ONE = 1
BUF_REFCOUNT_MASK = (1 << BUF_REFCOUNT_BITS) - 1
BUF_USAGECOUNT_SHIFT = BUF_REFCOUNT_BITS                              # 18
BUF_USAGECOUNT_MASK = ((1 << BUF_USAGECOUNT_BITS) - 1) << BUF_USAGECOUNT_SHIFT
BUF_USAGECOUNT_ONE = 1 << BUF_REFCOUNT_BITS
BUF_FLAG_SHIFT = BUF_REFCOUNT_BITS + BUF_USAGECOUNT_BITS              # 22
BUF_FLAG_MASK = ((1 << BUF_FLAG_BITS) - 1) << BUF_FLAG_SHIFT


def _flag(n):
    return 1 << (BUF_FLAG_SHIFT + n)


BM_LOCKED = _flag(0)              # buffer header lock (not modelled)
BM_DIRTY = _flag(1)               # data needs writing
BM_VALID = _flag(2)               # data is valid
BM_TAG_VALID = _flag(3)           # tag is assigned: the buffer table has an entry
BM_IO_IN_PROGRESS = _flag(4)
BM_IO_ERROR = _flag(5)
BM_PIN_COUNT_WAITER = _flag(7)
BM_CHECKPOINT_NEEDED = _flag(8)   # must be written by the running checkpoint
BM_PERMANENT = _flag(9)           # not unlogged: written at every checkpoint

MAX_BACKENDS_BITS = 18
BM_LOCK_SHIFT = BUF_FLAG_SHIFT + BUF_FLAG_BITS                         # 34
BM_LOCK_VAL_SHARED = 1 << BM_LOCK_SHIFT
BM_LOCK_VAL_SHARE_EXCLUSIVE = 1 << (BM_LOCK_SHIFT + MAX_BACKENDS_BITS)
BM_LOCK_VAL_EXCLUSIVE = 1 << (BM_LOCK_SHIFT + MAX_BACKENDS_BITS + 1)
BM_LOCK_MASK = (((1 << MAX_BACKENDS_BITS) - 1) << BM_LOCK_SHIFT
                | BM_LOCK_VAL_SHARE_EXCLUSIVE | BM_LOCK_VAL_EXCLUSIVE)

BM_MAX_USAGE_COUNT = 5

FLAG_NAMES = {BM_DIRTY: "dirty", BM_VALID: "valid", BM_TAG_VALID: "tag_valid",
              BM_IO_IN_PROGRESS: "io", BM_CHECKPOINT_NEEDED: "checkpoint_needed",
              BM_PERMANENT: "permanent"}

# BufferLockMode (bufmgr.h)
SHARE, SHARE_EXCLUSIVE, EXCLUSIVE = "share", "share-exclusive", "exclusive"
_LOCK_VAL = {SHARE: BM_LOCK_VAL_SHARED, SHARE_EXCLUSIVE: BM_LOCK_VAL_SHARE_EXCLUSIVE,
             EXCLUSIVE: BM_LOCK_VAL_EXCLUSIVE}

MAIN_FORKNUM, FSM_FORKNUM, VISIBILITYMAP_FORKNUM, INIT_FORKNUM = 0, 1, 2, 3
FORK_SUFFIX = {MAIN_FORKNUM: "", FSM_FORKNUM: "_fsm", VISIBILITYMAP_FORKNUM: "_vm",
               INIT_FORKNUM: "_init"}


def refcount(state):
    return state & BUF_REFCOUNT_MASK


def usagecount(state):
    return (state & BUF_USAGECOUNT_MASK) >> BUF_USAGECOUNT_SHIFT


class RelFileLocator(NamedTuple):
    spc: int        # tablespace oid (1663 is pg_default)
    db: int         # database oid
    rel: int        # relfilenode


class BufferTag(NamedTuple):
    """Which page a buffer holds: enough to find the file and the block
    without the catalog."""
    spc: int
    db: int
    rel: int
    fork: int
    block: int

    @property
    def locator(self):
        return RelFileLocator(self.spc, self.db, self.rel)


class BufferDesc:
    __slots__ = ("buf_id", "tag", "state")

    def __init__(self, buf_id):
        self.buf_id = buf_id
        self.tag = None             # ClearBufferTag()
        self.state = 0

    def __repr__(self):
        s = self.state
        flags = ",".join(n for f, n in FLAG_NAMES.items() if s & f)
        return (f"<buffer {self.buf_id} {self.tag} refcount={refcount(s)}"
                f" usage={usagecount(s)} {flags}>")


class NoUnpinnedBuffers(Exception):
    """StrategyGetBuffer() went all the way round and every buffer was pinned."""


class WouldWait(Exception):
    """The lock is held in a conflicting mode by another backend: PostgreSQL
    would sleep until it is released. tinypg has nobody to release it."""


class InvalidPage(Exception):
    """A page read from its file failed PageIsVerified(): ReadBuffer()
    reports "invalid page in block N of relation ..." as an ERROR."""


class FileSmgr:
    """The storage manager's part tinypg needs: each relation is one file
    per fork, <path><suffix>, registered under its RelFileLocator."""

    def __init__(self):
        self.paths = {}

    def register(self, locator, path):
        self.paths[locator] = path

    def path(self, locator, fork):
        return self.paths[locator] + FORK_SUFFIX[fork]

    def nblocks(self, locator, fork):
        p = self.path(locator, fork)
        return os.path.getsize(p) // BLCKSZ if os.path.exists(p) else 0

    def read(self, tag):
        with open(self.path(tag.locator, tag.fork), "rb") as f:
            f.seek(tag.block * BLCKSZ)
            data = f.read(BLCKSZ)
        if len(data) != BLCKSZ:
            raise IOError(f"could not read block {tag.block}: read only {len(data)} bytes")
        return data

    def write(self, tag, data):
        with open(self.path(tag.locator, tag.fork), "r+b") as f:
            f.seek(tag.block * BLCKSZ)
            f.write(data)

    def zeroextend(self, locator, fork, block, n):
        """smgrzeroextend(): the file grows by n pages of zeros."""
        with open(self.path(locator, fork), "ab") as f:
            assert f.tell() == block * BLCKSZ
            f.write(bytes(BLCKSZ * n))


class SharedBuffers:
    """The buffer pool: descriptors, blocks, the buffer table and the clock
    hand (StrategyControl->nextVictimBuffer). One per "cluster"."""

    def __init__(self, nbuffers, smgr=None, data_checksums=False):
        self.nbuffers = nbuffers
        self.descs = [BufferDesc(i) for i in range(nbuffers)]
        self.blocks = [bytearray(BLCKSZ) for _ in range(nbuffers)]
        self.table = {}                 # BufferTag -> buf_id (buf_table.c)
        self.smgr = smgr or FileSmgr()
        self.next_victim = 0            # the clock hand
        self.complete_passes = 0
        self.wal = None                 # lesson 6: flushed before a page is written
        self.data_checksums = data_checksums   # lesson 7: pd_checksum set on every write
        # what EXPLAIN (BUFFERS) counts: hit, read, dirtied, written
        self.stats = {"hit": 0, "read": 0, "dirtied": 0, "written": 0, "evicted": 0}
        self.trace = None               # a list: the sweep appends what it does

    # ---- the clock sweep (freelist.c) ----

    def clock_sweep_tick(self):
        """ClockSweepTick(): the buffer under the hand; the hand moves on."""
        victim = self.next_victim
        self.next_victim += 1
        if self.next_victim >= self.nbuffers:
            self.next_victim = 0
            self.complete_passes += 1
        return victim

    def strategy_get_buffer(self):
        """StrategyGetBuffer(): run the clock until a buffer is unpinned and
        has usage count 0; pin it and return it. Every unpinned buffer the
        hand passes loses one from its usage count. Gives up after a whole
        round of pinned buffers with nothing changed."""
        trycounter = self.nbuffers
        while True:
            buf = self.descs[self.clock_sweep_tick()]
            if refcount(buf.state) != 0:
                if self.trace is not None:
                    self.trace.append(("pinned", buf.buf_id))
                trycounter -= 1
                if trycounter == 0:
                    raise NoUnpinnedBuffers("no unpinned buffers available")
                continue
            if usagecount(buf.state) != 0:
                buf.state -= BUF_USAGECOUNT_ONE
                if self.trace is not None:
                    self.trace.append(("decrement", buf.buf_id))
                trycounter = self.nbuffers
                continue
            buf.state += BUF_REFCOUNT_ONE           # pin it
            if self.trace is not None:
                self.trace.append(("victim", buf.buf_id))
            return buf

    # ---- writing a page out (bufmgr.c) ----

    def flush_buffer(self, buf, backend):
        """FlushBuffer(): the caller holds a pin and a share-exclusive or
        exclusive lock, so the page cannot change while it is written."""
        assert backend.locks.get(buf.buf_id) in (SHARE_EXCLUSIVE, EXCLUSIVE)
        page = Page.over(self.blocks[buf.buf_id])
        if self.wal is not None and buf.state & BM_PERMANENT:
            self.wal.flush(page.header().lsn)           # the WAL rule (lesson 6)
        self.before_write(buf, page)
        self.smgr.write(buf.tag, bytes(page.data))
        self.stats["written"] += 1
        buf.state &= ~(BM_DIRTY | BM_CHECKPOINT_NEEDED)  # TerminateBufferIO(clear_dirty)

    def before_write(self, buf, page):
        """PageSetChecksum() on the buffer itself, as FlushBuffer() does in
        19: the buffer keeps the checksum it was last written with."""
        if self.data_checksums:
            page_set_checksum(page.data, buf.tag.block)

    def buffer_sync(self, backend):
        """BufferSync(), as a checkpoint runs it: mark every dirty permanent
        buffer BM_CHECKPOINT_NEEDED, then write those, sorted by tablespace,
        relation, fork and block so that each file is written in order.
        (PostgreSQL also spreads the writes over checkpoint_completion_target
        of the interval and balances tablespaces; tinypg writes at once.)
        Returns the tags written."""
        todo = []
        for buf in self.descs:
            if buf.state & BM_DIRTY and buf.state & BM_PERMANENT:
                buf.state |= BM_CHECKPOINT_NEEDED
                todo.append(buf)
        todo.sort(key=lambda b: (b.tag.spc, b.tag.db, b.tag.rel, b.tag.fork, b.tag.block))
        written = []
        for buf in todo:
            if buf.state & BM_CHECKPOINT_NEEDED:        # SyncOneBuffer()
                buf.state += BUF_REFCOUNT_ONE           # PinBuffer_Locked()
                backend.private[buf.buf_id] = 1
                backend.lock(buf.buf_id, SHARE_EXCLUSIVE)
                self.flush_buffer(buf, backend)
                backend.unlock(buf.buf_id)
                backend.unpin(buf.buf_id)
                written.append(buf.tag)
        return written

    def invalidate_victim(self, buf):
        """InvalidateVictimBuffer(): take the buffer out of the buffer table
        and clear its tag, flags and usage count."""
        if refcount(buf.state) != 1 or buf.state & BM_DIRTY:
            return False
        del self.table[buf.tag]
        buf.tag = None
        buf.state &= ~(BUF_FLAG_MASK | BUF_USAGECOUNT_MASK)
        return True

    def get_victim_buffer(self, backend):
        """GetVictimBuffer(): a buffer pinned by backend and by nobody else,
        with no tag. A dirty victim is written first."""
        while True:
            buf = self.strategy_get_buffer()
            backend.private[buf.buf_id] = 1
            if buf.state & BM_DIRTY:
                if not backend.lock_conditional(buf.buf_id, SHARE_EXCLUSIVE):
                    backend.unpin(buf.buf_id)
                    continue
                self.flush_buffer(buf, backend)
                backend.unlock(buf.buf_id)
            if buf.state & BM_VALID:
                self.stats["evicted"] += 1
            if buf.state & BM_TAG_VALID and not self.invalidate_victim(buf):
                backend.unpin(buf.buf_id)
                continue
            return buf

    # ---- pg_buffercache's test functions (bufmgr.c) ----

    def _pin_unpinned(self, buf_id, backend):
        """The start of EvictUnpinnedBuffer() and MarkDirtyUnpinnedBuffer():
        a valid buffer nobody has pinned is pinned without touching its
        usage count (PinBuffer_Locked()); anything else is refused."""
        buf = self.descs[buf_id]
        if not buf.state & BM_VALID or refcount(buf.state) > 0:
            return None
        buf.state += BUF_REFCOUNT_ONE
        backend.private[buf_id] = 1
        return buf

    def evict_unpinned(self, buf_id, backend):
        """EvictUnpinnedBuffer(): (evicted, flushed)."""
        buf = self._pin_unpinned(buf_id, backend)
        if buf is None:
            return False, False
        flushed = bool(buf.state & BM_DIRTY)
        if flushed:
            backend.lock(buf_id, SHARE_EXCLUSIVE)
            self.flush_buffer(buf, backend)
            backend.unlock(buf_id)
        evicted = self.invalidate_victim(buf)
        backend.unpin(buf_id)
        return evicted, flushed

    def mark_dirty_unpinned(self, buf_id, backend):
        """MarkDirtyUnpinnedBuffer(): (dirtied, already_dirty)."""
        buf = self._pin_unpinned(buf_id, backend)
        if buf is None:
            return False, False
        already = bool(buf.state & BM_DIRTY)
        if not already:
            backend.lock(buf_id, EXCLUSIVE)
            backend.mark_dirty(buf_id)
            backend.unlock(buf_id)
        backend.unpin(buf_id)
        return not already, already

    def snapshot(self):
        """What pg_buffercache shows: one row per buffer, everything but the
        buffer number NULL (None) unless the buffer holds a valid page."""
        rows = []
        for d in self.descs:
            valid = d.state & BM_VALID and d.state & BM_TAG_VALID
            rows.append({"bufferid": d.buf_id + 1,
                         "tag": list(d.tag) if valid else None,
                         "isdirty": bool(d.state & BM_DIRTY) if valid else None,
                         "usagecount": usagecount(d.state) if valid else None,
                         "pinning_backends": refcount(d.state) if valid else None})
        return rows


class Backend:
    """One backend's view of the pool: the pins it holds (its private
    reference counts) and the content locks it holds. A buffer's shared
    refcount counts backends, not pins: a backend that pins a buffer twice
    adds one."""

    def __init__(self, pool):
        self.pool = pool
        self.private = {}       # buf_id -> how many times this backend pinned it
        self.locks = {}         # buf_id -> mode

    # ---- pins ----

    def pin(self, buf_id):
        """PinBuffer() with the default strategy. The first pin of this
        backend adds to the shared refcount and, up to 5, to the usage count."""
        buf = self.pool.descs[buf_id]
        if buf_id in self.private:
            self.private[buf_id] += 1
        else:
            buf.state += BUF_REFCOUNT_ONE
            if usagecount(buf.state) < BM_MAX_USAGE_COUNT:
                buf.state += BUF_USAGECOUNT_ONE
            self.private[buf_id] = 1
        return bool(buf.state & BM_VALID)

    def unpin(self, buf_id):
        """UnpinBuffer(): the last of this backend's pins drops the shared one."""
        assert buf_id not in self.locks, "unpinning a buffer that is still locked"
        self.private[buf_id] -= 1
        if self.private[buf_id] == 0:
            del self.private[buf_id]
            self.pool.descs[buf_id].state -= BUF_REFCOUNT_ONE

    def read_buffer(self, rel, fork, block, zero=False):
        """ReadBuffer(): the buffer holding the page, pinned. A hit pins the
        buffer the table points at; a miss takes a victim, gives it the new
        tag with usage count 1, and reads the page into it. With checksums
        on, a page read from the file must pass PageIsVerified().

        zero is RBM_ZERO_AND_LOCK, which redo uses when it will overwrite
        the page anyway: nothing is read (a miss gets a zeroed buffer, and a
        file too short is extended with zeros), and the buffer is returned
        exclusively locked."""
        from .checksum import page_is_verified
        pool = self.pool
        tag = BufferTag(rel.spc, rel.db, rel.rel, fork, block)
        buf_id = pool.table.get(tag)                     # BufTableLookup()
        if buf_id is not None:
            self.pin(buf_id)
            pool.stats["hit"] += 1
            if zero:
                self.lock(buf_id, EXCLUSIVE)
            return buf_id
        buf = pool.get_victim_buffer(self)               # BufferAlloc()
        if zero:
            n = pool.smgr.nblocks(rel, fork)
            if block >= n:
                pool.smgr.zeroextend(rel, fork, n, block + 1 - n)
            data = bytes(BLCKSZ)
        else:
            data = pool.smgr.read(tag)                   # the read itself
            ok, computed, stored = page_is_verified(data, block, pool.data_checksums)
            if not ok:
                self.unpin(buf.buf_id)
                raise InvalidPage(f"page verification failed, calculated checksum {computed}"
                                  f" but expected {stored}; invalid page in block {block}"
                                  f" of relation {rel.spc}/{rel.db}/{rel.rel}")
        pool.table[tag] = buf.buf_id
        buf.tag = tag
        buf.state |= BM_TAG_VALID | BUF_USAGECOUNT_ONE | BM_PERMANENT
        pool.blocks[buf.buf_id][:] = data
        buf.state |= BM_VALID
        pool.stats["read"] += 1
        if zero:
            self.lock(buf.buf_id, EXCLUSIVE)
        return buf.buf_id

    def extend(self, rel, fork):
        """ExtendBufferedRel() by one block, the first (only) buffer locked
        exclusively (EB_LOCK_FIRST): a zeroed buffer for the next block
        number, and the file grows by a page of zeros."""
        pool = self.pool
        buf = pool.get_victim_buffer(self)
        pool.blocks[buf.buf_id][:] = bytes(BLCKSZ)
        block = pool.smgr.nblocks(rel, fork)
        tag = BufferTag(rel.spc, rel.db, rel.rel, fork, block)
        pool.table[tag] = buf.buf_id
        buf.tag = tag
        buf.state |= BM_TAG_VALID | BUF_USAGECOUNT_ONE | BM_PERMANENT
        pool.smgr.zeroextend(rel, fork, block, 1)
        self.lock(buf.buf_id, EXCLUSIVE)
        buf.state |= BM_VALID
        return block, buf.buf_id

    def release(self, buf_id):
        """ReleaseBuffer()"""
        self.unpin(buf_id)

    def unlock_release(self, buf_id):
        """UnlockReleaseBuffer()"""
        self.unlock(buf_id)
        self.unpin(buf_id)

    # ---- content locks ----

    def _attempt(self, buf_id, mode):
        """BufferLockAttempt(): True if taken. Exclusive needs no lock held at
        all; share-exclusive conflicts with exclusive and share-exclusive;
        share conflicts only with exclusive."""
        buf = self.pool.descs[buf_id]
        if mode == EXCLUSIVE:
            free = buf.state & BM_LOCK_MASK == 0
        elif mode == SHARE_EXCLUSIVE:
            free = buf.state & (BM_LOCK_VAL_EXCLUSIVE | BM_LOCK_VAL_SHARE_EXCLUSIVE) == 0
        else:
            free = buf.state & BM_LOCK_VAL_EXCLUSIVE == 0
        if free:
            buf.state += _LOCK_VAL[mode]
            self.locks[buf_id] = mode
        return free

    def lock(self, buf_id, mode):
        """LockBuffer(): one must pin before locking, and a backend may not
        lock a buffer it has already locked."""
        assert buf_id in self.private, "lock a buffer only while it is pinned"
        assert buf_id not in self.locks, "this backend already holds a lock on it"
        if not self._attempt(buf_id, mode):
            raise WouldWait(f"buffer {buf_id + 1}: {mode} lock conflicts with a lock"
                            f" another backend holds")

    def lock_conditional(self, buf_id, mode):
        """BufferLockConditional(): take the lock only if nobody would make
        us wait."""
        return self._attempt(buf_id, mode)

    def unlock(self, buf_id):
        mode = self.locks.pop(buf_id)
        self.pool.descs[buf_id].state -= _LOCK_VAL[mode]

    def page(self, buf_id):
        """BufferGetPage(): the page in the buffer itself, not a copy."""
        assert buf_id in self.private, "touch a buffer only while it is pinned"
        return Page.over(self.pool.blocks[buf_id])

    def mark_dirty(self, buf_id):
        """MarkBufferDirty(): needs a pin and the exclusive lock; otherwise
        someone could be writing the page out while it changes."""
        assert self.locks.get(buf_id) == EXCLUSIVE, "MarkBufferDirty needs the exclusive lock"
        buf = self.pool.descs[buf_id]
        if not buf.state & BM_DIRTY:
            self.pool.stats["dirtied"] += 1
        buf.state |= BM_DIRTY

    def mark_dirty_hint(self, buf_id, standard=True):
        """MarkBufferDirtyHint(): a change that needn't be logged (a hint
        bit), under a share-exclusive lock. If it makes the buffer dirty and
        checksums are on, the page may have to be logged whole first
        (XLogSaveBufferForHint()), and then pd_lsn is that record's end:
        a torn write of a page whose checksum covers the hint would
        otherwise be unrepairable."""
        from .wal import log_hint
        assert self.locks.get(buf_id) in (SHARE_EXCLUSIVE, EXCLUSIVE)
        pool, buf = self.pool, self.pool.descs[buf_id]
        if buf.state & BM_DIRTY:
            return None
        buf.state |= BM_DIRTY
        pool.stats["dirtied"] += 1
        if pool.wal is None or not pool.data_checksums or not buf.state & BM_PERMANENT:
            return None
        page = Page.over(pool.blocks[buf_id])
        logged = log_hint(pool.wal, buf.tag.locator, buf.tag.block, page.data,
                          fork=buf.tag.fork, standard=standard)
        if logged:
            page.set_header(lsn=logged[1])
        return logged

    def flush_all(self):
        """FlushRelationsAllBuffers()-like: write every dirty buffer now,
        each pinned without counting a use and share-exclusive locked."""
        for buf in self.pool.descs:
            if buf.state & BM_VALID and buf.state & BM_DIRTY:
                buf.state += BUF_REFCOUNT_ONE           # PinBuffer_Locked()
                self.private[buf.buf_id] = 1
                self.lock(buf.buf_id, SHARE_EXCLUSIVE)
                self.pool.flush_buffer(buf, self)
                self.unlock(buf.buf_id)
                self.unpin(buf.buf_id)
