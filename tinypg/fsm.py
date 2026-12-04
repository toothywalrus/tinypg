"""The free space map: a table's _fsm fork (src/backend/storage/freespace/).

One byte per heap page says roughly how much room it has: its free space
divided by 32 (a "category", 0 to 255). The bytes are the leaves of a binary
tree in which every node holds the larger of its two children, so the root
says how much room the best page has and a search can walk down to it.

A tree for 2^32 heap pages does not fit one page, so it is a tree of pages:
each FSM page is a binary tree of 4095 inner nodes and 4069 leaves, and a
leaf of an upper page holds the root value of a lower page. Three levels
cover every block a table can have. The pages are stored depth first, so
for a table under 4069 pages the file is the root (block 0), one middle
page (block 1) and one bottom page (block 2), whose leaves are the heap
pages.

The map is a hint. It is not WAL-logged as such: a change dirties the page
the way a hint bit does (with data checksums on, that writes a full-page
image the first time after a checkpoint, which is where FSM pages get a
pd_lsn). Readers check what it says against the page itself. It is updated
when an inserter finds a page too full for its row, by VACUUM, and by
pruning that makes a page all-visible (not modelled here).

What tinypg leaves out: locking, and truncating the map with its table.
"""

import os
import struct

from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, Page, maxalign

FSM_CATEGORIES = 256
FSM_CAT_STEP = BLCKSZ // FSM_CATEGORIES                           # 32
# MaxHeapTupleSize: the largest tuple a heap page can hold
MAX_HEAP_TUPLE_SIZE = BLCKSZ - maxalign(SIZE_OF_PAGE_HEADER + SIZE_OF_ITEM_ID)   # 8160
MAX_FSM_REQUEST_SIZE = MAX_HEAP_TUPLE_SIZE

# FSMPageData, at PageGetContents(): int fp_next_slot, then uint8 fp_nodes[]
CONTENTS = maxalign(SIZE_OF_PAGE_HEADER)                          # 24
NODES = CONTENTS + 4                                              # 28
NODES_PER_PAGE = BLCKSZ - NODES                                   # 8164
NON_LEAF_NODES_PER_PAGE = BLCKSZ // 2 - 1                         # 4095
LEAF_NODES_PER_PAGE = NODES_PER_PAGE - NON_LEAF_NODES_PER_PAGE    # 4069
SLOTS_PER_FSM_PAGE = LEAF_NODES_PER_PAGE
FSM_TREE_DEPTH = 3 if SLOTS_PER_FSM_PAGE >= 1626 else 4
FSM_ROOT_LEVEL = FSM_TREE_DEPTH - 1
FSM_BOTTOM_LEVEL = 0
FSM_ROOT_ADDRESS = (FSM_ROOT_LEVEL, 0)        # an address is (level, logical page number)


def avail_to_cat(avail):
    """fsm_space_avail_to_cat(): free bytes to a category, rounding down."""
    if avail >= MAX_FSM_REQUEST_SIZE:
        return 255
    return min(avail // FSM_CAT_STEP, 254)


def needed_to_cat(needed):
    """fsm_space_needed_to_cat(): bytes wanted to a category, rounding up."""
    if needed > MAX_FSM_REQUEST_SIZE:
        raise ValueError(f"invalid FSM request size {needed}")
    if needed == 0:
        return 1
    return min((needed + FSM_CAT_STEP - 1) // FSM_CAT_STEP, 255)


# ---- one FSM page: a binary tree in an array (fsmpage.c) ----

def leftchild(x):
    return 2 * x + 1


def parentof(x):
    return (x - 1) // 2


def rightneighbor(x):
    """The next node to the right on the same level, wrapping around."""
    x += 1
    if ((x + 1) & x) == 0:        # stepped onto the next level's first node
        x = parentof(x)
    return x


class FSMPage:
    def __init__(self, page):
        self.page = page          # a page.Page; the tree is in its "free space"

    def node(self, n):
        return self.page.data[NODES + n]

    def set_node(self, n, v):
        self.page.data[NODES + n] = v

    @property
    def next_slot(self):
        return struct.unpack_from("<i", self.page.data, CONTENTS)[0]

    @next_slot.setter
    def next_slot(self, v):
        struct.pack_into("<i", self.page.data, CONTENTS, v)

    def get_avail(self, slot):
        return self.node(NON_LEAF_NODES_PER_PAGE + slot)

    def max_avail(self):
        return self.node(0)

    def set_avail(self, slot, value):
        """fsm_set_avail(): set a leaf, then fix its ancestors on the way up,
        stopping at the first one that does not change. True if changed."""
        nodeno = NON_LEAF_NODES_PER_PAGE + slot
        if self.node(nodeno) == value and value <= self.node(0):
            return False
        self.set_node(nodeno, value)
        while nodeno > 0:
            nodeno = parentof(nodeno)
            lchild = leftchild(nodeno)
            newvalue = self.node(lchild)
            if lchild + 1 < NODES_PER_PAGE:
                newvalue = max(newvalue, self.node(lchild + 1))
            if self.node(nodeno) == newvalue:
                break
            self.set_node(nodeno, newvalue)
        if value > self.node(0):
            raise ValueError("corrupt FSM page")   # PostgreSQL rebuilds it
        return True

    def search_avail(self, minvalue, advancenext, path=None):
        """fsm_search_avail(): a slot with at least minvalue, or -1.

        Start at fp_next_slot; while the node is too small, step right
        (wrapping around) and climb to the parent, so each step looks at a
        subtree twice the size. Then go down, left child first. Remember
        where to start next time: this slot, or the one after it."""
        if self.node(0) < minvalue:
            return -1
        target = self.next_slot
        if target < 0 or target >= LEAF_NODES_PER_PAGE:
            target = 0
        nodeno = target + NON_LEAF_NODES_PER_PAGE
        while nodeno > 0:
            if path is not None:
                path.append(nodeno)
            if self.node(nodeno) >= minvalue:
                break
            nodeno = parentof(rightneighbor(nodeno))
        while nodeno < NON_LEAF_NODES_PER_PAGE:
            if path is not None and (not path or path[-1] != nodeno):
                path.append(nodeno)
            child = leftchild(nodeno)
            if child < NODES_PER_PAGE and self.node(child) >= minvalue:
                nodeno = child
                continue
            child += 1
            if child < NODES_PER_PAGE and self.node(child) >= minvalue:
                nodeno = child
            else:
                raise ValueError("corrupt FSM page")   # PostgreSQL rebuilds it
        if path is not None and path[-1] != nodeno:
            path.append(nodeno)
        slot = nodeno - NON_LEAF_NODES_PER_PAGE
        self.next_slot = slot + (1 if advancenext else 0)
        return slot


# ---- the tree of pages (freespace.c) ----

def logical_to_physical(addr):
    """fsm_logical_to_physical(): where a page of the tree is in the file.
    Depth-first order: every upper page comes just before its first child."""
    level, logpageno = addr
    leafno = logpageno
    for _ in range(level):
        leafno *= SLOTS_PER_FSM_PAGE
    pages = 0
    for _ in range(FSM_TREE_DEPTH):
        pages += leafno + 1
        leafno //= SLOTS_PER_FSM_PAGE
    pages -= level
    return pages - 1


def get_location(heapblk):
    """fsm_get_location(): the bottom page and slot of a heap block."""
    return (FSM_BOTTOM_LEVEL, heapblk // SLOTS_PER_FSM_PAGE), heapblk % SLOTS_PER_FSM_PAGE


def get_heap_blk(addr, slot):
    return addr[1] * SLOTS_PER_FSM_PAGE + slot


def get_parent(addr):
    return (addr[0] + 1, addr[1] // SLOTS_PER_FSM_PAGE), addr[1] % SLOTS_PER_FSM_PAGE


def get_child(addr, slot):
    return (addr[0] - 1, addr[1] * SLOTS_PER_FSM_PAGE + slot)


class FreeSpaceMap:
    """A table's _fsm file. heap_nblocks() says how long the table is."""

    def __init__(self, path, heap_nblocks):
        self.path = path
        self.heap_nblocks = heap_nblocks
        self.trace = None         # a list: search() appends what it visits

    def nblocks(self):
        return os.path.getsize(self.path) // BLCKSZ if os.path.exists(self.path) else 0

    def write(self, blkno, page):
        with open(self.path, "r+b") as f:
            f.seek(blkno * BLCKSZ)
            f.write(page.data)

    def readbuf(self, addr, extend):
        """fsm_readbuf(): (block, FSMPage), or None past the end of the file
        unless extend. Extending adds zeroed pages; a zeroed page gets a
        page header (PageInit) the first time it is read through here."""
        blkno = logical_to_physical(addr)
        if blkno >= self.nblocks():
            if not extend:
                return None
            with open(self.path, "ab") as f:             # fsm_extend()
                f.write(bytes(BLCKSZ * (blkno + 1 - self.nblocks())))
        with open(self.path, "rb") as f:
            f.seek(blkno * BLCKSZ)
            page = Page(f.read(BLCKSZ))
        if page.header().upper == 0:                     # PageIsNew()
            page.init()
            self.write(blkno, page)
        return blkno, FSMPage(page)

    def set_and_search(self, addr, slot, new_value, min_value):
        """fsm_set_and_search()"""
        blkno, fp = self.readbuf(addr, True)
        fp.set_avail(slot, new_value)
        newslot = -1
        if min_value != 0:
            newslot = fp.search_avail(min_value, addr[0] == FSM_BOTTOM_LEVEL)
        self.write(blkno, fp.page)
        return newslot

    def search(self, min_cat):
        """fsm_search(): from the root down to a heap block with at least
        min_cat, or None. A lower page that disagrees with its parent gets
        its parent corrected, and the search starts again."""
        addr = FSM_ROOT_ADDRESS
        restarts = 0
        while restarts <= 10000:
            got = self.readbuf(addr, False)
            slot, max_avail = -1, 0
            if got is not None:
                blkno, fp = got
                path = [] if self.trace is not None else None
                start = fp.next_slot
                slot = fp.search_avail(min_cat, addr[0] == FSM_BOTTOM_LEVEL, path)
                if self.trace is not None:
                    self.trace.append({"block": blkno, "start": start, "slot": slot,
                                       "path": path})
                self.write(blkno, fp.page)                # fp_next_slot moved
                if slot == -1:
                    max_avail = fp.max_avail()
            if slot != -1:
                if addr[0] == FSM_BOTTOM_LEVEL:
                    blk = get_heap_blk(addr, slot)
                    if blk < self.heap_nblocks():         # fsm_does_block_exist()
                        return blk
                    # past the end of the table: clear it and start again
                    # (the C code then steps to the root's child `slot`, and
                    # so does tinypg)
                    fp.set_avail(slot, 0)
                    self.write(blkno, fp.page)
                    restarts += 1
                    addr = FSM_ROOT_ADDRESS
                addr = get_child(addr, slot)
            elif addr[0] == FSM_ROOT_LEVEL:
                return None
            else:
                parent, parentslot = get_parent(addr)
                self.set_and_search(parent, parentslot, max_avail, 0)
                restarts += 1
                addr = FSM_ROOT_ADDRESS
        return None

    def get_page_with_free_space(self, needed):
        """GetPageWithFreeSpace()"""
        return self.search(needed_to_cat(needed))

    def record_and_get(self, old_page, old_avail, needed):
        """RecordAndGetPageWithFreeSpace(): note that old_page has only
        old_avail bytes, and find another page; one on the same bottom FSM
        page is preferred, searched while it is at hand."""
        addr, slot = get_location(old_page)
        search_cat = needed_to_cat(needed)
        search_slot = self.set_and_search(addr, slot, avail_to_cat(old_avail), search_cat)
        if search_slot != -1:
            blk = get_heap_blk(addr, search_slot)
            if blk < self.heap_nblocks():
                return blk
        return self.search(search_cat)

    def record(self, heapblk, avail):
        """RecordPageWithFreeSpace(): only the bottom page changes; the
        pages above learn of it at the next vacuum_range()."""
        addr, slot = get_location(heapblk)
        self.set_and_search(addr, slot, avail_to_cat(avail), 0)

    def vacuum_range(self, start, end):
        """FreeSpaceMapVacuumRange(): bring the upper levels up to date for
        heap blocks start..end-1, and reset every fp_next_slot visited."""
        if end > start:
            self._vacuum_page(FSM_ROOT_ADDRESS, start, end)

    def _vacuum_page(self, addr, start, end):
        """fsm_vacuum_page(): returns the page's max, or None past the end."""
        got = self.readbuf(addr, False)
        if got is None:
            return None
        blkno, fp = got
        if addr[0] > FSM_BOTTOM_LEVEL:
            fsm_start, start_slot = get_location(start)
            fsm_end, end_slot = get_location(end - 1)
            while fsm_start[0] < addr[0]:
                fsm_start, start_slot = get_parent(fsm_start)
                fsm_end, end_slot = get_parent(fsm_end)
            if fsm_start[1] != addr[1]:
                start_slot = SLOTS_PER_FSM_PAGE if fsm_start[1] > addr[1] else 0
            if fsm_end[1] != addr[1]:
                end_slot = SLOTS_PER_FSM_PAGE - 1 if fsm_end[1] > addr[1] else -1
            eof = False
            for slot in range(start_slot, end_slot + 1):
                child = 0
                if not eof:
                    child = self._vacuum_page(get_child(addr, slot), start, end)
                    if child is None:
                        eof, child = True, 0
                if fp.get_avail(slot) != child:
                    fp.set_avail(slot, child)
        fp.next_slot = 0                  # prefer low-numbered pages again
        self.write(blkno, fp.page)
        return fp.max_avail()

    def peek(self, blkno):
        """An FSM page as it is in the file, without initializing it."""
        with open(self.path, "rb") as f:
            f.seek(blkno * BLCKSZ)
            return FSMPage(Page(f.read(BLCKSZ)))
