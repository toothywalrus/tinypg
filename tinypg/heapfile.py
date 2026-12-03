"""A table: one file of BLCKSZ-byte pages, block 0 first.

PostgreSQL keeps a table's main data in base/<database oid>/<relfilenode>,
split into 1 GB segment files. tinypg uses a single file and reads and
writes pages directly: there is no buffer manager, free space map or WAL
yet. Each of those is a later lesson.
"""

import os

from .heaptuple import (MAX_HEAP_TUPLES_PER_PAGE, decode_columns, form_tuple,
                        read_header, set_ctid)
from .page import BLCKSZ, Page, PageFull


class HeapFile:
    def __init__(self, path, types):
        self.path = path
        self.types = list(types)
        if not os.path.exists(path):
            open(path, "wb").close()          # CREATE TABLE: an empty file

    def nblocks(self):
        return os.path.getsize(self.path) // BLCKSZ

    def read_page(self, blkno):
        with open(self.path, "rb") as f:
            f.seek(blkno * BLCKSZ)
            return Page(f.read(BLCKSZ))

    def write_page(self, blkno, page):
        with open(self.path, "r+b") as f:
            f.seek(blkno * BLCKSZ)
            f.write(page.data)

    def insert(self, values, xid, cid=0):
        """heap_insert(): store one row, return its ctid (block, offset).

        Like PostgreSQL with no free space map to ask, try the last page
        and add a new one when the row does not fit there.
        """
        tup = form_tuple(values, self.types, xmin=xid, cid=cid)
        offnum = None
        if self.nblocks() > 0:
            blkno = self.nblocks() - 1
            page = self.read_page(blkno)
            try:
                offnum = page.add_item(tup, max_items=MAX_HEAP_TUPLES_PER_PAGE)
            except PageFull:
                pass
        if offnum is None:
            blkno, page = self.nblocks(), Page()   # extend the file by one page
            offnum = page.add_item(tup, max_items=MAX_HEAP_TUPLES_PER_PAGE)
        # RelationPutHeapTuple(): the stored tuple's t_ctid is its own TID.
        lp = page.item_id(offnum)
        set_ctid(memoryview(page.data)[lp.off:lp.off + lp.len], blkno, offnum)
        # PostgreSQL 19's heap_insert() sets pd_prune_xid to the oldest
        # inserting xid, so a later visit can prune or mark the page.
        prune = page.header().prune_xid
        if prune == 0 or xid < prune:
            page.set_header(prune_xid=xid)
        self.write_page(blkno, page)
        return blkno, offnum

    def fetch(self, tid):
        """The row at ctid (block, offset), or IndexError."""
        blkno, offnum = tid
        if not 0 <= blkno < self.nblocks():
            raise IndexError(f"no block {blkno}")
        return decode_columns(self.read_page(blkno).get_item(offnum), self.types)

    def scan(self):
        """Every (ctid, header, values), in physical order."""
        for blkno in range(self.nblocks()):
            page = self.read_page(blkno)
            for offnum in range(1, page.max_offset() + 1):
                tup = page.get_item(offnum)
                yield (blkno, offnum), read_header(tup), decode_columns(tup, self.types)
