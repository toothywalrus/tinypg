"""Reading PostgreSQL 19's GIN indexes (lesson 21).

GIN is an inverted index. It takes each indexed value apart into keys (the
elements of an array, the words of a text) and keeps, for every distinct
key, the sorted list of the rows it occurs in. The keys are the entries of
a B-tree, the entry tree. A short list is stored inside its entry, a long
one in a B-tree of its own, the posting tree. New rows can wait in a
pending list before they are put in (README in src/backend/access/gin).

Here, for one column of type int4[]: the metapage, the entry tree, posting
lists packed with varbyte encoding and unpacked again (ginpostinglist.c),
posting trees, the pending list, and the searches for "contains all of"
and "has one of". Not here: changing an index, NULL keys and empty arrays,
and several columns.
"""

import struct
from typing import NamedTuple

from .btree import ITUP_HEADER, INDEX_SIZE_MASK, SIZE_OF_ITUP
from .page import BLCKSZ, SIZE_OF_PAGE_HEADER

INVALID_BLOCK = 0xFFFFFFFF
GIN_DATA, GIN_LEAF, GIN_DELETED, GIN_META, GIN_LIST = 1, 2, 4, 8, 16
GIN_ROOT_BLKNO = 1
GIN_TREE_POSTING = 0xFFFF
GIN_ITUP_COMPRESSED = 1 << 31
OFFSET_BITS = 11                         # MaxHeapTuplesPerPageBits

OPAQUE = struct.Struct("<IHH")           # GinPageOpaqueData: rightlink, maxoff, flags
META = struct.Struct("<IIIIqIIIxxxxqi")  # GinMetaPageData
TID = struct.Struct("<HHH")
KEY = struct.Struct("<i")
POSTING_ITEM = struct.Struct("<HHHHH")   # PostingItem: child block, right bound
DATA_START = SIZE_OF_PAGE_HEADER + 8     # GinDataPageGetData(): after the right bound


class Opaque(NamedTuple):
    rightlink: int
    maxoff: int
    flags: int


class Meta(NamedTuple):
    head: int
    tail: int
    tail_free: int
    pending_pages: int
    pending_tuples: int
    total_pages: int
    entry_pages: int
    data_pages: int
    entries: int
    version: int


def opaque(page):
    return Opaque(*OPAQUE.unpack_from(page.data, BLCKSZ - OPAQUE.size))


def read_meta(page):
    return Meta(*META.unpack_from(page.data, SIZE_OF_PAGE_HEADER))


# -- posting lists (ginpostinglist.c) --

def tid_to_int(tid):
    """A TID as one number: the offset number in the low 11 bits."""
    return tid[0] << OFFSET_BITS | tid[1]


def encode_posting(tids):
    """ginCompressPostingList(): the first TID as it is, the number of
    bytes that follow, and then the distance from each TID to the next in
    as few bytes as it needs: 7 bits a byte, low bits first, the high bit
    set when another byte follows. Padded to an even length."""
    packed = bytearray()
    for before, tid in zip(tids, tids[1:]):
        delta = tid_to_int(tid) - tid_to_int(before)
        while delta > 0x7F:
            packed.append(0x80 | delta & 0x7F)
            delta >>= 7
        packed.append(delta)
    blk, off = tids[0]
    return (TID.pack(blk >> 16, blk & 0xFFFF, off) + struct.pack("<H", len(packed)) + packed
            + bytes(len(packed) % 2))


def decode_posting(data, pos=0):
    """One packed list at data[pos:]; returns (its TIDs, where it ends)."""
    hi, lo, off, nbytes = struct.unpack_from("<HHHH", data, pos)
    tids = [(hi << 16 | lo, off)]
    value, delta, shift = tid_to_int(tids[0]), 0, 0
    pos += 8
    for byte in data[pos:pos + nbytes]:
        delta |= (byte & 0x7F) << shift
        shift += 7
        if not byte & 0x80:
            value += delta
            tids.append((value >> OFFSET_BITS, value & (1 << OFFSET_BITS) - 1))
            delta = shift = 0
    return tids, pos + nbytes + nbytes % 2


# -- the entry tree --

class Entry(NamedTuple):
    """A leaf entry: the key and either its packed posting list or the
    root block of its posting tree."""
    key: int
    count: int | None                    # None: a posting tree
    packed: bytes
    tree: int | None


def key_of(t):
    return KEY.unpack_from(t, SIZE_OF_ITUP)[0]


def parse_entry(t):
    """A leaf entry is an index tuple whose t_tid means something else:
    where in the tuple the posting list starts and how many TIDs it has,
    or the posting tree's root block and the magic number 0xFFFF."""
    hi, lo, n, info = ITUP_HEADER.unpack_from(t, 0)
    blk = hi << 16 | lo
    if n == GIN_TREE_POSTING:
        return Entry(key_of(t), None, b"", blk)
    assert blk & GIN_ITUP_COMPRESSED
    start = blk & ~GIN_ITUP_COMPRESSED
    _, end = decode_posting(t, start)
    assert end <= info & INDEX_SIZE_MASK
    return Entry(key_of(t), n, t[start:end], None)


class GinIndex:
    """read(blkno) returns a Page; every read is noted in self.reads."""

    def __init__(self, read):
        self.reads = []
        self._read = read

    def page(self, blkno):
        self.reads.append(blkno)
        return self._read(blkno)

    def find_leaf(self, key):
        """Down the entry tree. An internal item holds a child's block and
        the largest key under it, so the child to follow is the first whose
        key is >= the one sought, or the last."""
        page = self.page(GIN_ROOT_BLKNO)
        while not opaque(page).flags & GIN_LEAF:
            items = [page.get_item(n) for n in range(1, page.max_offset() + 1)]
            t = next((t for t in items[:-1] if key_of(t) >= key), items[-1])
            hi, lo, _, _ = ITUP_HEADER.unpack_from(t, 0)
            page = self.page(hi << 16 | lo)
        return page

    def entries(self):
        """Every leaf entry in key order."""
        page = self.find_leaf(-2 ** 31)
        while True:
            for n in range(1, page.max_offset() + 1):
                yield parse_entry(page.get_item(n))
            if opaque(page).rightlink == INVALID_BLOCK:
                return
            page = self.page(opaque(page).rightlink)

    def rows_of(self, entry):
        """All the TIDs of an entry, from its list or its posting tree."""
        if entry.tree is None:
            return decode_posting(entry.packed)[0]
        page = self.page(entry.tree)
        while not opaque(page).flags & GIN_LEAF:
            hi, lo, *_ = POSTING_ITEM.unpack_from(page.data, DATA_START)
            page = self.page(hi << 16 | lo)
        tids = []
        while True:
            pos, end = DATA_START, page.header().lower
            while pos < end:
                more, pos = decode_posting(page.data, pos)
                tids += more
            if opaque(page).rightlink == INVALID_BLOCK:
                return tids
            page = self.page(opaque(page).rightlink)

    def lookup(self, key):
        """One key's TIDs in the tree; empty when the key has no entry."""
        page = self.find_leaf(key)
        for n in range(1, page.max_offset() + 1):
            t = page.get_item(n)
            if key_of(t) == key:
                return self.rows_of(parse_entry(t))
        return []

    def pending(self):
        """The pending list: {TID: its keys}, in the order it was added."""
        rows, blkno = {}, read_meta(self.page(0)).head
        while blkno != INVALID_BLOCK:
            page = self.page(blkno)
            assert opaque(page).flags & GIN_LIST
            for n in range(1, page.max_offset() + 1):
                t = page.get_item(n)
                hi, lo, off, _ = ITUP_HEADER.unpack_from(t, 0)
                rows.setdefault((hi << 16 | lo, off), []).append(key_of(t))
            blkno = opaque(page).rightlink
        return rows

    def contains(self, keys):
        """col @> keys: the rows with every key. The pending list is read
        through, then the keys' lists are intersected."""
        waiting = [tid for tid, have in self.pending().items() if set(keys) <= set(have)]
        lists = [set(self.lookup(k)) for k in keys]
        return sorted(set.intersection(*lists) | set(waiting))

    def overlaps(self, keys):
        """col && keys: the rows with at least one of them."""
        waiting = [tid for tid, have in self.pending().items() if set(keys) & set(have)]
        return sorted(set().union(waiting, *(self.lookup(k) for k in keys)))
