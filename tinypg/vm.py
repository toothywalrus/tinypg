"""The visibility map (lesson 15): two bits per heap page in a fork of its
own (visibilitymap.c).

Bit 0 of a page's pair, all-visible, says every tuple on the heap page is
visible to every snapshot, now and later: no tuple is dead, none was
inserted or deleted by a transaction some snapshot still sees as
running. Bit 1, all-frozen, says moreover that every tuple is frozen
(lesson 16), so no VACUUM ever needs to read the page. All-frozen is set
only together with all-visible, and cleared with it when the page changes.

The map's pages are ordinary pages: a 24-byte header with nothing after
it (pd_lower 24) and then the bitmap, MAPSIZE = 8192 - 24 = 8168 bytes,
four heap pages to the byte, lowest heap page in the lowest two bits. One
map page covers 32,672 heap pages, 255 MB of table.

Who reads the bits: an index-only scan, which visits the heap for an entry
only when its page isn't all-visible (nodeIndexonlyscan.c), and VACUUM,
which skips runs of all-visible pages (all-frozen ones in an aggressive
VACUUM) of at least SKIP_PAGES_THRESHOLD pages (vacuumlazy.c,
heap_vac_scan_next_block() and find_next_unskippable_block()). Who sets
them: the heap passes of VACUUM (lesson 14) and, in PostgreSQL 19, a read
that prunes a page it finds all-visible; both in the WAL record of the
prune. Who clears them: any insert, update, delete or row lock on the
page (lock: all-frozen only), in that change's own WAL record.

tinypg has no WAL replay for this; replay_records() applies the WAL
records a recording saved: the bits a PRUNE_* record sets (its vm_flags),
the bits a DELETE or INSERT clears (flag bit 0 of the record:
XLH_DELETE_ALL_VISIBLE_CLEARED, XLH_INSERT_ALL_VISIBLE_CLEARED). An UPDATE,
which can clear two pages' bits, and a row lock are not handled.

Left out: map pages past the first in the skip logic's I/O (any number of
map pages works here), truncation, eager scanning (enabled only for
tables of at least 8,192 pages), and the race between pinning the map
page and locking the heap page that heapam.c handles.
"""

import re

from .page import BLCKSZ, SIZE_OF_PAGE_HEADER, Page, maxalign

BITS_PER_HEAPBLOCK = 2
ALL_VISIBLE = 0x01
ALL_FROZEN = 0x02
VALID_BITS = ALL_VISIBLE | ALL_FROZEN
MAPSIZE = BLCKSZ - maxalign(SIZE_OF_PAGE_HEADER)
HEAPBLOCKS_PER_BYTE = 8 // BITS_PER_HEAPBLOCK
HEAPBLOCKS_PER_PAGE = MAPSIZE * HEAPBLOCKS_PER_BYTE
VISIBLE_MASK8 = 0x55
FROZEN_MASK8 = 0xAA
SKIP_PAGES_THRESHOLD = 32


def heapblk_to_mapblock(blk):
    return blk // HEAPBLOCKS_PER_PAGE


def heapblk_to_mapbyte(blk):
    return blk % HEAPBLOCKS_PER_PAGE // HEAPBLOCKS_PER_BYTE


def heapblk_to_offset(blk):
    return blk % HEAPBLOCKS_PER_BYTE * BITS_PER_HEAPBLOCK


class VisibilityMap:
    """The _vm fork: a list of pages, which starts empty (no fork). A page
    is added, PageInit()'d, when a bit on it is first set (vm_extend());
    reading past the end returns 0 bits without extending."""

    def __init__(self):
        self.pages = []

    def _map(self, blk, extend):
        mapblock = heapblk_to_mapblock(blk)
        if mapblock >= len(self.pages):
            if not extend:
                return None
            while len(self.pages) <= mapblock:
                self.pages.append(Page())
        return self.pages[mapblock].data

    def set(self, blk, flags):
        """visibilitymap_set(): OR the flags into the page's pair; returns
        the bits before."""
        assert flags & VALID_BITS == flags and flags != ALL_FROZEN
        data = self._map(blk, extend=True)
        i = SIZE_OF_PAGE_HEADER + heapblk_to_mapbyte(blk)
        status = data[i] >> heapblk_to_offset(blk) & VALID_BITS
        data[i] |= flags << heapblk_to_offset(blk)
        return status

    def clear(self, blk, flags=VALID_BITS):
        """visibilitymap_clear(): clear the flags; never all-visible alone,
        which would leave all-frozen set. True if a bit was set."""
        assert flags != ALL_VISIBLE
        data = self._map(blk, extend=False)
        if data is None:
            return False
        i = SIZE_OF_PAGE_HEADER + heapblk_to_mapbyte(blk)
        mask = flags << heapblk_to_offset(blk)
        if not data[i] & mask:
            return False
        data[i] &= ~mask & 0xFF
        return True

    def get_status(self, blk):
        data = self._map(blk, extend=False)
        if data is None:
            return 0
        return data[SIZE_OF_PAGE_HEADER + heapblk_to_mapbyte(blk)] >> heapblk_to_offset(blk) \
            & VALID_BITS

    def count(self):
        """visibilitymap_count(): (all-visible, all-frozen), counting the
        low and the high bit of every pair on every page."""
        visible = frozen = 0
        for page in self.pages:
            for b in page.data[SIZE_OF_PAGE_HEADER:]:
                visible += bin(b & VISIBLE_MASK8).count("1")
                frozen += bin(b & FROZEN_MASK8).count("1")
        return visible, frozen


def scan_blocks(vm, rel_pages, aggressive=False, skipwithvm=True):
    """The heap pages VACUUM's first pass reads, in order:
    heap_vac_scan_next_block() with find_next_unskippable_block(), without
    eager scanning. A page is unskippable if it isn't all-visible, if it is
    the last page, or, in an aggressive VACUUM, if it isn't all-frozen. A
    run of skippable pages before the next unskippable one is skipped only
    if it is at least SKIP_PAGES_THRESHOLD long; otherwise it is read too.
    Returns the pages and whether an all-visible page that isn't all-frozen
    was skipped (then relfrozenxid can't advance)."""
    scanned, skippedallvis = [], False
    next_unskippable = -1
    block = 0
    while block < rel_pages:
        if block > next_unskippable:
            skipsallvis = False
            nxt = next_unskippable + 1
            while True:
                bits = vm.get_status(nxt)
                if not bits & ALL_VISIBLE or nxt == rel_pages - 1 or not skipwithvm:
                    break
                if bits & ALL_FROZEN:
                    nxt += 1
                    continue
                if aggressive:
                    break
                skipsallvis = True
                nxt += 1
            next_unskippable = nxt
            if next_unskippable - block >= SKIP_PAGES_THRESHOLD:
                block = next_unskippable
                skippedallvis |= skipsallvis
        scanned.append(block)
        block += 1
    return scanned, skippedallvis


def heap_fetches(tids, vm, on_fetch=None):
    """An index-only scan over the entries' TIDs, in index order: it reads
    the heap only for a TID whose page isn't all-visible in the map
    (VM_ALL_VISIBLE() in IndexOnlyNext()). on_fetch(block), if given, runs
    after each heap fetch: a fetch can itself set the page's bit, when the
    read's prune finds the page all-visible. Returns the number of
    fetches, EXPLAIN ANALYZE's "Heap Fetches"."""
    n = 0
    for block, _ in tids:
        if not vm.get_status(block) & ALL_VISIBLE:
            n += 1
            if on_fetch:
                on_fetch(block)
    return n


def replay_records(vm, rows, rel="t"):
    """Apply the map changes of WAL records, given as the recorder saves
    pg_get_wal_block_info() rows (start LSN, fork, block, type,
    description), several rows per record. A record's heap block is its
    row on the main fork. Returns the records applied: (type, heap block,
    'set'/'clear', flags)."""
    done, seen = [], set()
    for start, fork, blk, rtype, desc in rows:
        if fork != rel or start in seen:
            continue
        seen.add(start)
        blk = int(blk)
        if rtype.startswith("PRUNE_"):
            m = re.search(r"vm_flags: 0x(\w+)", desc)
            if m and int(m.group(1), 16):
                flags = int(m.group(1), 16)
                vm.set(blk, flags)
                done.append((rtype, blk, "set", flags))
        elif rtype in ("DELETE", "INSERT", "INSERT+INIT"):
            m = re.search(r"flags: 0x(\w+)", desc)
            if m and int(m.group(1), 16) & 0x01:
                vm.clear(blk, VALID_BITS)
                done.append((rtype, blk, "clear", VALID_BITS))
    return done


__all__ = ["ALL_VISIBLE", "ALL_FROZEN", "VALID_BITS", "MAPSIZE", "HEAPBLOCKS_PER_PAGE",
           "SKIP_PAGES_THRESHOLD", "heapblk_to_mapblock", "heapblk_to_mapbyte",
           "heapblk_to_offset", "VisibilityMap", "scan_blocks", "heap_fetches",
           "replay_records"]
