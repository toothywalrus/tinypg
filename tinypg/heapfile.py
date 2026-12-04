"""A table: one file of BLCKSZ-byte pages, block 0 first.

PostgreSQL keeps a table's main data in base/<database oid>/<relfilenode>,
split into 1 GB segment files. tinypg uses a single file. Without a buffer
pool it reads and writes pages directly; with one (bufmgr.py, lesson 5)
every page is read into a shared buffer, pinned and locked there, changed
in place and marked dirty, and reaches the file when the buffer is written.
Next to the file is its free space map, <path>_fsm (fsm.py), which tinypg
still reads and writes directly, and a table may have a TOAST relation
(toast.py) for values too big to keep inline.

With a WAL (wal.py, lesson 6), every insert is logged first: the record's
end LSN becomes the page's pd_lsn, and the log is flushed that far before
the page is written, by the pool when it writes the buffer, or here when
there is no pool.
"""

import os
import struct

from .bufmgr import EXCLUSIVE, MAIN_FORKNUM, SHARE, Backend, RelFileLocator
from .fsm import MAX_HEAP_TUPLE_SIZE, FreeSpaceMap
from .heaptuple import (MAX_HEAP_TUPLES_PER_PAGE, deform_datums, deform_tuple,
                        form_tuple, make_desc, read_header, set_ctid)
from .page import BLCKSZ, PD_ALL_VISIBLE, Page, maxalign
from .wal import log_heap_insert


class HeapFile:
    def __init__(self, path, types, toast=None, pool=None, locator=None, wal=None):
        self.path = path
        self.desc = make_desc(types)
        self.toast = toast            # a toast.ToastRel, or None
        # An INSERT forms its tuple from the plan's output row, whose
        # descriptor takes attstorage from pg_type rather than from the
        # column, so even a STORAGE PLAIN column gets 1-byte headers (the
        # comment above ATT_IS_PACKABLE in heaptuple.c gives this example).
        self.insert_desc = [a._replace(storage=a.type.storage) for a in self.desc]
        if not os.path.exists(path):
            open(path, "wb").close()          # CREATE TABLE: an empty file
        self.fsm = FreeSpaceMap(path + "_fsm", self.nblocks)
        self.target_block = None              # rd_targblock: where this session last inserted
        self.pool = pool                      # a bufmgr.SharedBuffers, or None
        self.wal = wal                        # a wal.WAL, or None
        self.locator = locator or RelFileLocator(1663, 5, 16384)
        if pool is not None:
            pool.smgr.register(self.locator, path)
            self.backend = Backend(pool)

    def new_session(self):
        """A new backend: PostgreSQL caches the last insert target per
        backend (in the relation cache), so a new one starts without."""
        self.target_block = None
        if self.pool is not None:
            assert not self.backend.private, "a session ended holding pins"
            self.backend = Backend(self.pool)
        if self.toast:
            self.toast.heap.new_session()

    def nblocks(self):
        return os.path.getsize(self.path) // BLCKSZ

    def read_page(self, blkno):
        """A copy of page blkno. Through the pool: pin, share lock, copy,
        unlock and unpin."""
        if self.pool is not None:
            buf = self.backend.read_buffer(self.locator, MAIN_FORKNUM, blkno)
            self.backend.lock(buf, SHARE)
            page = Page(bytes(self.backend.page(buf).data))
            self.backend.unlock_release(buf)
            return page
        with open(self.path, "rb") as f:
            f.seek(blkno * BLCKSZ)
            return Page(f.read(BLCKSZ))

    def write_page(self, blkno, page):
        with open(self.path, "r+b" if os.path.exists(self.path) else "w+b") as f:
            f.seek(blkno * BLCKSZ)
            f.write(page.data)

    def insert(self, values, xid, cid=0, trace=None):
        """heap_insert(): store one row, return its ctid (block, offset).

        A tuple longer than TOAST_TUPLE_THRESHOLD goes through the toaster
        first (heap_prepare_insert()); its rebuilt tuple uses the table's
        own descriptor, as heap_toast_insert_or_update() does.
        """
        from .toast import TOAST_TUPLE_THRESHOLD, toast_insert
        tup = form_tuple(values, self.insert_desc, xmin=xid, cid=cid)
        if len(tup) > TOAST_TUPLE_THRESHOLD:
            tup = toast_insert(tup, self.desc, self.toast, xid, cid, trace)
        return self.put_tuple(tup, xid)

    def page_for_tuple(self, length):
        """RelationGetBufferForTuple(): a block with room for the tuple.

        First the page this session last inserted into; with none, ask the
        free space map; if it knows of nothing, try the last page. A page
        that turns out too full is recorded in the map with what it really
        has, and the map is asked again. When it has nothing, add a page.
        (fillfactor is left out: tinypg's tables keep no space free.)
        """
        need = maxalign(length)
        if need > MAX_HEAP_TUPLE_SIZE:
            raise ValueError(f"row is too big: size {need}, maximum size {MAX_HEAP_TUPLE_SIZE}")
        target = self.target_block
        if target is None:
            target = self.fsm.get_page_with_free_space(need)
        if target is None and self.nblocks() > 0:
            target = self.nblocks() - 1
        while target is not None:
            buf, page = self.get_for_update(target)
            free = page.heap_free_space()
            if need <= free:
                self.target_block = target
                return target, page, buf
            if buf is not None:
                self.backend.unlock_release(buf)
            target = self.fsm.record_and_get(target, free, need)
        self.target_block = None
        if self.pool is None:
            blkno = self.nblocks()              # RelationAddBlocks(): one new page
            self.write_page(blkno, Page())
            self.target_block = blkno
            return blkno, self.read_page(blkno), None
        # ExtendBufferedRel(): a zeroed buffer, locked; the page is
        # initialized in the buffer and the buffer marked dirty
        blkno, buf = self.backend.extend(self.locator, MAIN_FORKNUM)
        page = self.backend.page(buf)
        page.init()
        self.backend.mark_dirty(buf)
        self.target_block = blkno
        return blkno, page, buf

    def get_for_update(self, blkno):
        """(buffer, page) to change: through the pool, the page in its
        buffer, pinned and exclusively locked; without one, a copy (buffer
        None) that put_tuple() writes back."""
        if self.pool is None:
            return None, self.read_page(blkno)
        buf = self.backend.read_buffer(self.locator, MAIN_FORKNUM, blkno)
        self.backend.lock(buf, EXCLUSIVE)
        return buf, self.backend.page(buf)

    def put_tuple(self, tup, xid):
        """RelationGetBufferForTuple() and RelationPutHeapTuple(): put a
        formed tuple on a page and return its ctid."""
        blkno, page, buf = self.page_for_tuple(len(tup))
        offnum = page.add_item(tup, max_items=MAX_HEAP_TUPLES_PER_PAGE)
        h = page.header()
        all_visible = bool(h.flags & PD_ALL_VISIBLE)
        if all_visible:                         # no longer true for everyone
            page.set_header(flags=h.flags & ~PD_ALL_VISIBLE)
        # RelationPutHeapTuple(): the stored tuple's t_ctid is its own TID.
        lp = page.item_id(offnum)
        set_ctid(memoryview(page.data)[lp.off:lp.off + lp.len], blkno, offnum)
        # PostgreSQL 19's heap_insert() sets pd_prune_xid to the oldest
        # inserting xid, so a later visit can prune or mark the page.
        prune = page.header().prune_xid
        if prune == 0 or xid < prune:
            page.set_header(prune_xid=xid)
        if buf is not None:
            self.backend.mark_dirty(buf)
        if self.wal is not None:
            # XLogInsert(), then PageSetLSN(): pd_lsn is the record's end
            init = offnum == 1 and page.max_offset() == 1
            _, end = log_heap_insert(self.wal, self.locator, blkno, offnum, tup, xid,
                                     init, all_visible, page=bytes(page.data))
            page.set_header(lsn=end)
        if buf is None:
            if self.wal is not None:
                self.wal.flush(page.header().lsn)   # the log first, then the page
            self.write_page(blkno, page)
        else:
            self.backend.unlock_release(buf)
        return blkno, offnum

    def set_xmin_committed(self, blkno):
        """What a scan does when it finds the inserting transactions of a
        page's tuples committed: set HEAP_XMIN_COMMITTED on each, so the
        next look needn't ask the commit log. tinypg takes every xmin as
        committed. 19 sets them in a batch under a share-exclusive lock and
        then calls MarkBufferDirtyHint() once (heapam_visibility.c), which
        may log the page whole (lesson 7). Returns how many it set."""
        from .bufmgr import SHARE_EXCLUSIVE
        from .heaptuple import HEAP_XMIN_COMMITTED, HEAP_XMIN_INVALID
        buf = self.backend.read_buffer(self.locator, MAIN_FORKNUM, blkno)
        self.backend.lock(buf, SHARE_EXCLUSIVE)
        page = self.backend.page(buf)
        n = 0
        for off in range(1, page.max_offset() + 1):
            lp = page.item_id(off)
            if lp.flags != 1:                       # LP_NORMAL only
                continue
            mask, = struct.unpack_from("<H", page.data, lp.off + 20)
            if not mask & (HEAP_XMIN_COMMITTED | HEAP_XMIN_INVALID):
                struct.pack_into("<H", page.data, lp.off + 20, mask | HEAP_XMIN_COMMITTED)
                n += 1
        if n:
            self.backend.mark_dirty_hint(buf)
        self.backend.unlock_release(buf)
        return n

    def detoast(self, datum):
        from .toast import detoast
        return detoast(datum, self.toast)

    def fetch(self, tid):
        """The row at ctid (block, offset), or IndexError."""
        blkno, offnum = tid
        if not 0 <= blkno < self.nblocks():
            raise IndexError(f"no block {blkno}")
        return deform_tuple(self.read_page(blkno).get_item(offnum), self.desc, self.detoast)

    def scan_datums(self):
        """Every (ctid, header, stored column bytes), in physical order."""
        for blkno in range(self.nblocks()):
            page = self.read_page(blkno)
            for offnum in range(1, page.max_offset() + 1):
                tup = page.get_item(offnum)
                yield (blkno, offnum), read_header(tup), deform_datums(tup, self.desc)

    def scan(self):
        """Every (ctid, header, values), in physical order."""
        for blkno in range(self.nblocks()):
            page = self.read_page(blkno)
            for offnum in range(1, page.max_offset() + 1):
                tup = page.get_item(offnum)
                yield (blkno, offnum), read_header(tup), deform_tuple(tup, self.desc, self.detoast)
