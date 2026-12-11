"""B-tree index pages, laid out as PostgreSQL 19's nbtree lays them out
(lesson 17).

A B-tree index is a file of 8 KB pages like a table, but its pages hold
index tuples (itup.h) and end in 16 bytes of special space,
BTPageOpaqueData (nbtree.h): the left and right sibling, the page's level
(0 for leaves) and flags. Block 0 is the metapage, which says where the
root is. Every page but the rightmost on its level starts with a high
key, an upper bound for the keys on it, and links to its right sibling:
Lehman and Yao's additions, which let a search that reached a page after
it split notice and move right (README in src/backend/access/nbtree).

Here:
  - index tuples: plain ones pointing at a heap TID, and pivot tuples
    (high keys and downlinks) with their attributes counted in t_tid;
  - the special space, the metapage, _bt_pageinit();
  - building an index from sorted entries as CREATE INDEX does
    (nbtsort.c's _bt_buildadd() and _bt_uppershutdown()), with suffix
    truncation of leaf high keys (_bt_truncate());
  - searching: _bt_compare(), _bt_binsrch(), _bt_moveright() and
    _bt_search(), on pages a read function hands out, so that a search
    can be given pages from different moments.

Posting list tuples, which deduplication makes (lesson 19), hold one key
and a sorted list of heap TIDs: heap_tid() is their first, max_heap_tid()
their last, and a search for a TID in between compares equal to them.

tinypg's B-tree has one key column of type int4. Not here: inserting and
splitting (lessons 18 and 19), NULL keys,
INCLUDE columns, DESC order, backward scans, and the scan machinery above
_bt_search() (_bt_first(), _bt_readpage()).
"""

import struct
from typing import NamedTuple

from .page import BLCKSZ, ITEM_ID, LP_NORMAL, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, Page, \
    maxalign, pack_item_id

# -- index tuples (itup.h, nbtree.h) --

ITUP_HEADER = struct.Struct("<HHHH")     # t_tid: bi_hi, bi_lo, ip_posid; t_info
SIZE_OF_ITUP = ITUP_HEADER.size          # 8
INDEX_SIZE_MASK = 0x1FFF
INDEX_ALT_TID_MASK = 0x2000              # INDEX_AM_RESERVED_BIT: nbtree's own meaning
BT_OFFSET_MASK = 0x0FFF
BT_PIVOT_HEAP_TID_ATTR = 0x1000
BT_IS_POSTING = 0x2000
KEY = struct.Struct("<i")                # the one key column, an int4
SIZE_OF_TID = 6                          # ItemPointerData
NKEYATTS = 1


def tid_of(t):
    """t_tid as (block, offset), whatever it means for this tuple."""
    hi, lo, off, _ = ITUP_HEADER.unpack_from(t, 0)
    return hi << 16 | lo, off


def info(t):
    return ITUP_HEADER.unpack_from(t, 0)[3]


def tuple_size(t):
    """IndexTupleSize(): the size t_info records."""
    return info(t) & INDEX_SIZE_MASK


def with_tid(t, block, off):
    t = bytearray(t)
    struct.pack_into("<HHH", t, 0, block >> 16, block & 0xFFFF, off)
    return bytes(t)


def with_info(t, value):
    t = bytearray(t)
    struct.pack_into("<H", t, 6, value)
    return bytes(t)


def form_tuple(key, heap_tid):
    """index_form_tuple() for one int4 and no NULL: an 8-byte header, the
    value at offset 8, the whole MAXALIGNed to 16 bytes, and that size in
    t_info."""
    size = maxalign(SIZE_OF_ITUP + KEY.size)
    t = bytearray(size)
    ITUP_HEADER.pack_into(t, 0, heap_tid[0] >> 16, heap_tid[0] & 0xFFFF, heap_tid[1], size)
    KEY.pack_into(t, SIZE_OF_ITUP, key)
    return bytes(t)


def is_pivot(t):
    """BTreeTupleIsPivot(): INDEX_ALT_TID_MASK set and BT_IS_POSTING not."""
    return bool(info(t) & INDEX_ALT_TID_MASK) and not tid_of(t)[1] & BT_IS_POSTING


def is_posting(t):
    return bool(info(t) & INDEX_ALT_TID_MASK) and bool(tid_of(t)[1] & BT_IS_POSTING)


def natts(t):
    """BTreeTupleGetNAtts(): a pivot counts its key attributes in t_tid's
    offset; any other tuple has all of the index's."""
    return tid_of(t)[1] & BT_OFFSET_MASK if is_pivot(t) else NKEYATTS


def key_of(t):
    """The key, or None where it was truncated away (minus infinity)."""
    return KEY.unpack_from(t, SIZE_OF_ITUP)[0] if natts(t) >= 1 else None


def downlink(t):
    """BTreeTupleGetDownLink(): a pivot's child block, in t_tid's block."""
    return tid_of(t)[0]


def heap_tid(t):
    """BTreeTupleGetHeapTID(): a pivot's tiebreaker TID if it kept one (at
    its very end), else None; a posting list's first TID; otherwise
    t_tid."""
    if is_pivot(t):
        if tid_of(t)[1] & BT_PIVOT_HEAP_TID_ATTR:
            return tid_at(t, tuple_size(t) - SIZE_OF_TID)
        return None
    if is_posting(t):
        return tid_at(t, posting_offset(t))
    return tid_of(t)


def max_heap_tid(t):
    """BTreeTupleGetMaxHeapTID(): the tuple's (last) heap TID."""
    if is_posting(t):
        return tid_at(t, posting_offset(t) + (n_posting(t) - 1) * SIZE_OF_TID)
    return heap_tid(t)


def n_posting(t):
    """BTreeTupleGetNPosting(): a posting list tuple counts its TIDs in
    t_tid's offset, beside BT_IS_POSTING."""
    return tid_of(t)[1] & BT_OFFSET_MASK


def posting_offset(t):
    """BTreeTupleGetPostingOffset(): where the TIDs start, in t_tid's
    block."""
    return tid_of(t)[0]


def posting_tids(t):
    """A posting list tuple's heap TIDs, in order; a plain tuple's one."""
    if is_posting(t):
        return [tid_at(t, posting_offset(t) + i * SIZE_OF_TID) for i in range(n_posting(t))]
    return [tid_of(t)]


def tid_at(t, pos):
    hi, lo, off = struct.unpack_from("<HHH", t, pos)
    return hi << 16 | lo, off


def pack_tid(tid):
    return struct.pack("<HHH", tid[0] >> 16, tid[0] & 0xFFFF, tid[1])


def set_natts(t, n, heaptid=False):
    """BTreeTupleSetNAtts(): mark t a pivot with n key attributes (and a
    heap TID at its end if heaptid). The block part of t_tid is left as it
    was."""
    t = with_info(t, info(t) | INDEX_ALT_TID_MASK)
    block, _ = tid_of(t)
    return with_tid(t, block, n | (BT_PIVOT_HEAP_TID_ATTR if heaptid else 0))


def set_downlink(t, block):
    return with_tid(t, block, tid_of(t)[1])


def minus_infinity(t):
    """What _bt_sortaddtup() and _bt_split() store as the first data item
    of an internal page: t's header alone, size 8, no attributes. Its
    downlink is t's."""
    t = with_info(t[:SIZE_OF_ITUP], SIZE_OF_ITUP)
    return set_natts(t, 0)


def keep_natts(lastleft, firstright):
    """_bt_keep_natts(): how many key attributes a new high key must keep
    to tell lastleft (the last tuple staying left) from firstright: 1 if
    the keys differ, NKEYATTS + 1 (keep them all and add a heap TID) if
    they are equal."""
    return 1 if key_of(lastleft) != key_of(firstright) else NKEYATTS + 1


def truncate(lastleft, firstright):
    """_bt_truncate(): the new high key of a leaf page being split (or
    finished, in a build), made from firstright. With one key column,
    index_truncate_tuple() returns a copy; the copy becomes a pivot. When
    the keys are equal the pivot also gets lastleft's heap TID at its end,
    so that it still separates the two."""
    keep = keep_natts(lastleft, firstright)
    pivot = firstright[:tuple_size(firstright)]
    if keep <= NKEYATTS:
        return set_natts(pivot, keep)
    size = maxalign(tuple_size(pivot)) + maxalign(SIZE_OF_TID)
    tidpivot = bytearray(size)
    tidpivot[:maxalign(tuple_size(pivot))] = pivot[:maxalign(tuple_size(pivot))]
    tidpivot = with_info(tidpivot, info(tidpivot) & ~INDEX_SIZE_MASK | size)
    tidpivot = bytearray(set_natts(tidpivot, NKEYATTS, heaptid=True))
    tidpivot[size - SIZE_OF_TID:size] = pack_tid(max_heap_tid(lastleft))
    return bytes(tidpivot)


def describe(t):
    """A tuple in a line: its key ("-inf" where truncated) and what its
    t_tid means."""
    k = key_of(t)
    k = "-inf" if k is None else str(k)
    if is_pivot(t):
        h = heap_tid(t)
        return f"pivot {k}" + (f" htid {h}" if h else "") + f" -> {downlink(t)}"
    return f"{k} {heap_tid(t)}"


# -- the special space and the metapage (nbtree.h, nbtpage.c) --

BT_OPAQUE = struct.Struct("<IIIHH")      # btpo_prev btpo_next btpo_level btpo_flags btpo_cycleid
SIZE_OF_BT_OPAQUE = BT_OPAQUE.size       # 16

BTP_LEAF = 1 << 0
BTP_ROOT = 1 << 1
BTP_DELETED = 1 << 2
BTP_META = 1 << 3
BTP_HALF_DEAD = 1 << 4
BTP_SPLIT_END = 1 << 5
BTP_HAS_GARBAGE = 1 << 6
BTP_INCOMPLETE_SPLIT = 1 << 7
BTP_HAS_FULLXID = 1 << 8

P_NONE = 0
P_HIKEY = 1
P_FIRSTKEY = 2

BTREE_METAPAGE = 0
BTREE_MAGIC = 0x053162
BTREE_VERSION = 4
BTREE_DEFAULT_FILLFACTOR = 90
BTREE_NONLEAF_FILLFACTOR = 70


class Opaque(NamedTuple):
    prev: int
    next: int
    level: int
    flags: int
    cycleid: int


def opaque(page):
    """BTPageGetOpaque(): the special space at pd_special."""
    return Opaque(*BT_OPAQUE.unpack_from(page.data, page.header().special))


def set_opaque(page, **changes):
    o = opaque(page)._replace(**changes)
    BT_OPAQUE.pack_into(page.data, page.header().special, *o)


def is_leaf(o):
    return bool(o.flags & BTP_LEAF)


def is_rightmost(o):
    return o.next == P_NONE


def first_data_key(o):
    """P_FIRSTDATAKEY(): a rightmost page has no high key, so its data
    starts at item 1; any other page's at item 2."""
    return P_HIKEY if is_rightmost(o) else P_FIRSTKEY


def pageinit(page):
    """_bt_pageinit(): PageInit() with 16 bytes of special space, zeroed."""
    page.init(SIZE_OF_BT_OPAQUE)


# BTMetaPageData, at PageGetContents(): seven uint32, a float8 (aligned
# to 8, so at offset 32) and a bool; 48 bytes with the padding.
META = struct.Struct("<7I4xd?7x")


class Meta(NamedTuple):
    magic: int
    version: int
    root: int
    level: int
    fastroot: int
    fastlevel: int
    last_cleanup_num_delpages: int
    last_cleanup_num_heap_tuples: float
    allequalimage: bool


def init_metapage(page, root, level, allequalimage=True):
    """_bt_initmetapage(): the metapage of an index whose root is block
    root at level level (P_NONE and 0 for an empty index)."""
    pageinit(page)
    META.pack_into(page.data, SIZE_OF_PAGE_HEADER, BTREE_MAGIC, BTREE_VERSION, root, level,
                   root, level, 0, -1.0, allequalimage)
    set_opaque(page, flags=BTP_META)
    page.set_header(lower=SIZE_OF_PAGE_HEADER + META.size)


def get_meta(page):
    return Meta(*META.unpack_from(page.data, SIZE_OF_PAGE_HEADER))


def set_meta(page, **changes):
    m = get_meta(page)._replace(**changes)
    META.pack_into(page.data, SIZE_OF_PAGE_HEADER, *m)


# -- PageAddItem() and friends for index pages (bufpage.c) --

def add_item(page, item, offnum):
    """PageAddItem() without overwrite, at offnum: when offnum is not past
    the last line pointer, those from offnum on move up one to make room.
    Returns False when the item does not fit."""
    h = page.header()
    limit = page.max_offset() + 1
    assert 1 <= offnum <= limit
    lower = h.lower + SIZE_OF_ITEM_ID
    upper = h.upper - maxalign(len(item))
    if lower > upper:
        return False
    pos = SIZE_OF_PAGE_HEADER + (offnum - 1) * SIZE_OF_ITEM_ID
    if offnum < limit:
        page.data[pos + SIZE_OF_ITEM_ID:h.lower + SIZE_OF_ITEM_ID] = page.data[pos:h.lower]
    ITEM_ID.pack_into(page.data, pos, pack_item_id(upper, LP_NORMAL, len(item)))
    page.data[upper:upper + len(item)] = item
    page.set_header(lower=lower, upper=upper)
    return True


def set_item_id(page, offnum, off, length, flags=LP_NORMAL):
    ITEM_ID.pack_into(page.data, SIZE_OF_PAGE_HEADER + (offnum - 1) * SIZE_OF_ITEM_ID,
                      pack_item_id(off, flags, length))


def tuple_overwrite(page, offnum, newtup):
    """PageIndexTupleOverwrite(): replace item offnum in place. If its
    MAXALIGNed size changes, the tuple data before it (lower addresses)
    moves by the difference, and so do the line pointers into it."""
    h = page.header()
    lp = page.item_id(offnum)
    oldsize, newsize = maxalign(lp.len), maxalign(len(newtup))
    assert newsize <= oldsize + h.upper - h.lower
    diff = oldsize - newsize
    if diff:
        page.data[h.upper + diff:lp.off + diff] = page.data[h.upper:lp.off]
        page.set_header(upper=h.upper + diff)
        for n in range(1, page.max_offset() + 1):
            other = page.item_id(n)
            if other.len and other.off <= lp.off:
                set_item_id(page, n, other.off + diff, other.len, other.flags)
    set_item_id(page, offnum, lp.off + diff, len(newtup), lp.flags)
    page.data[lp.off + diff:lp.off + diff + len(newtup)] = newtup


def items(page):
    """Every item on the page, in line pointer order."""
    return [page.get_item(n) for n in range(1, page.max_offset() + 1)]


# -- CREATE INDEX: nbtsort.c --

class _Level:
    """BTPageState: the page being filled on one level of the tree."""

    def __init__(self, build, level):
        self.page = build.new_page(level)
        self.blkno = build.alloc()
        self.lowkey = None
        self.lastoff = P_HIKEY            # so that the first item goes to P_FIRSTKEY
        self.level = level
        self.full = (BLCKSZ * (100 - BTREE_NONLEAF_FILLFACTOR) // 100 if level > 0
                     else BLCKSZ * (100 - build.fillfactor) // 100)
        self.parent = None


class Build:
    """The B-tree _bt_load() writes from tuples in index order. pages maps
    block numbers to Pages; block 0, the metapage, is written last. on_page
    (if given) is called with each finished page's block number and level,
    in the order they are written."""

    def __init__(self, fillfactor=BTREE_DEFAULT_FILLFACTOR, on_page=None):
        self.fillfactor = fillfactor
        self.pages = {}
        self.alloced = BTREE_METAPAGE + 1
        self.on_page = on_page or (lambda blkno, level: None)

    def alloc(self):
        blkno = self.alloced
        self.alloced += 1
        return blkno

    def new_page(self, level):
        """_bt_blnewpage(): a page with no siblings yet, and the line pointer
        for the high key already counted in pd_lower, as if allocated."""
        page = Page()
        pageinit(page)
        set_opaque(page, prev=P_NONE, next=P_NONE, level=level,
                   flags=0 if level > 0 else BTP_LEAF, cycleid=0)
        page.set_header(lower=page.header().lower + SIZE_OF_ITEM_ID)
        return page

    def write(self, state):
        self.pages[state.blkno] = state.page
        self.on_page(state.blkno, state.level)

    def add(self, state, itup):
        """_bt_buildadd(): add itup to the page being filled on its level.
        If it does not fit, or the page is already past the fillfactor's
        free space, finish the page first: its last item moves to a new
        page, a truncated copy of it becomes the old page's high key, and
        the old page's low key goes up into the level above as a
        downlink."""
        page, last_off = state.page, state.lastoff
        pgspc = page.free_space()
        itupsz = maxalign(tuple_size(itup))
        isleaf = state.level == 0
        if (pgspc < itupsz + (maxalign(SIZE_OF_TID) if isleaf else 0)
                or (pgspc < state.full and last_off > P_FIRSTKEY)):
            opage, oblkno = page, state.blkno
            page = self.new_page(state.level)
            nblkno = self.alloc()
            ii = opage.item_id(last_off)
            oitup = opage.get_item(last_off)
            sort_add_tuple(page, oitup, P_FIRSTKEY, not isleaf)
            set_item_id(opage, P_HIKEY, ii.off, ii.len, ii.flags)      # *hii = *ii
            set_item_id(opage, last_off, 0, 0, 0)                       # ItemIdSetUnused()
            opage.set_header(lower=opage.header().lower - SIZE_OF_ITEM_ID)
            if isleaf:
                lastleft = opage.get_item(last_off - 1)
                tuple_overwrite(opage, P_HIKEY, truncate(lastleft, oitup))
                oitup = opage.get_item(P_HIKEY)
            if state.parent is None:
                state.parent = _Level(self, state.level + 1)
            self.add(state.parent, set_downlink(state.lowkey, oblkno))
            state.lowkey = oitup
            set_opaque(opage, next=nblkno)
            set_opaque(page, prev=oblkno, next=P_NONE)
            self.write(_Finished(opage, oblkno, state.level))
            state.page, state.blkno = page, nblkno
            last_off = P_FIRSTKEY
        if last_off == P_HIKEY:
            state.lowkey = set_natts(with_info(bytes(SIZE_OF_ITUP), SIZE_OF_ITUP), 0)
        last_off += 1
        sort_add_tuple(page, itup, last_off, not isleaf and last_off == P_FIRSTKEY)
        state.lastoff = last_off

    def finish(self, leaf):
        """_bt_uppershutdown(): the last page of each level gets its downlink
        in the level above; the top level's last (and only) page is the
        root. Rightmost pages have no high key, so their line pointers
        slide down one (_bt_slideleft()). Then the metapage."""
        root, rootlevel = P_NONE, 0
        state = leaf
        while state is not None:
            o = opaque(state.page)
            if state.parent is None:
                set_opaque(state.page, flags=o.flags | BTP_ROOT)
                root, rootlevel = state.blkno, state.level
            else:
                self.add(state.parent, set_downlink(state.lowkey, state.blkno))
            slide_left(state.page)
            self.write(state)
            state = state.parent
        meta = Page()
        init_metapage(meta, root, rootlevel)
        self.pages[BTREE_METAPAGE] = meta
        return root, rootlevel


class _Finished(NamedTuple):
    page: Page
    blkno: int
    level: int


def sort_add_tuple(page, itup, offnum, newfirstdataitem):
    """_bt_sortaddtup(): the first data item of an internal page is stored
    as minus infinity, its header alone."""
    if newfirstdataitem:
        itup = minus_infinity(itup)
    if not add_item(page, itup[:tuple_size(itup)], offnum):
        raise ValueError("failed to add item to the index page")


def slide_left(page):
    """_bt_slideleft(): a rightmost page needs no high key line pointer."""
    maxoff = page.max_offset()
    for off in range(P_FIRSTKEY, maxoff + 1):
        lp = page.item_id(off)
        set_item_id(page, off - 1, lp.off, lp.len, lp.flags)
    page.set_header(lower=page.header().lower - SIZE_OF_ITEM_ID)


def build(entries, fillfactor=BTREE_DEFAULT_FILLFACTOR, on_page=None):
    """CREATE INDEX on one int4 column: entries are (key, heap TID) pairs
    for every row, which are sorted by key and then TID, as the sort in
    _bt_spools_heapscan() leaves them. The keys must be distinct: with
    equal keys, the build would merge them into posting lists (lesson
    19). Returns the pages, block number to Page."""
    entries = sorted(entries)
    keys = [k for k, _ in entries]
    if len(set(keys)) != len(keys):
        raise ValueError("tinypg's build takes distinct keys only")
    b = Build(fillfactor, on_page)
    leaf = None
    for key, tid in entries:
        if leaf is None:
            leaf = _Level(b, 0)
        b.add(leaf, form_tuple(key, tid))
    if leaf is None:
        meta = Page()
        init_metapage(meta, P_NONE, 0)
        b.pages[BTREE_METAPAGE] = meta
    else:
        b.finish(leaf)
    return b.pages


# -- searching: nbtsearch.c --

def compare(page, offnum, key, scantid=None):
    """_bt_compare() for an insertion scan key (key, scantid): below zero
    if the scan key sorts before item offnum, zero if equal, above zero
    if after. The first data item of an internal page is minus infinity,
    whatever it holds. A pivot whose key was truncated away is minus
    infinity too. Without a scantid, a scan key equal to a pivot's key is
    greater when the pivot has no heap TID, so the search goes right of
    it, to where tuples with that key can be."""
    o = opaque(page)
    if not is_leaf(o) and offnum == first_data_key(o):
        return 1
    t = page.get_item(offnum)
    if natts(t) < NKEYATTS:
        return 1
    k = key_of(t)
    if key != k:
        return -1 if key < k else 1
    h = heap_tid(t)
    if scantid is None:
        return 1 if h is None else 0
    if h is None:
        return 1
    if scantid <= h or not is_posting(t):
        return 0 if scantid == h else -1 if scantid < h else 1
    # A scan TID within a posting list's range is equal to it.
    return 1 if scantid > max_heap_tid(t) else 0


def binsrch_posting(t, scantid):
    """_bt_binsrch_posting(): where scantid goes in posting list t, which
    compare() found equal to it: the first TID above it."""
    tids = posting_tids(t)
    low, high = 0, len(tids)
    while high > low:
        mid = low + (high - low) // 2
        if scantid > tids[mid]:
            low = mid + 1
        elif scantid < tids[mid]:
            high = mid
        else:
            return mid
    return low


def binsrch(page, key, scantid=None, probes=None):
    """_bt_binsrch(): on a leaf, the first item >= the scan key (perhaps
    one past the last); on an internal page, the last pivot < the scan
    key, whose downlink the search follows. probes, if a list, gets each
    (offset, comparison) the binary search made."""
    o = opaque(page)
    low, high = first_data_key(o), page.max_offset()
    if high < low:
        return low
    high += 1
    while high > low:
        mid = low + (high - low) // 2
        result = compare(page, mid, key, scantid)
        if probes is not None:
            probes.append((mid, result))
        if result >= 1:
            low = mid + 1
        else:
            high = mid
    if is_leaf(o):
        return low
    return low - 1


class Step(NamedTuple):
    """One page a search looked at: what it did there (descend,
    moveright, leaf), the item it chose, and its binary search probes."""
    blkno: int
    action: str
    offnum: int
    probes: list


def moveright(read, blkno, key, scantid=None, steps=None):
    """_bt_moveright(): while the page is not rightmost and the scan key
    is greater than its high key (or the page is deleted or half dead),
    the page has split since its parent was read: follow the right link.
    Returns the block number it stops at."""
    while True:
        page = read(blkno)
        o = opaque(page)
        if is_rightmost(o):
            return blkno
        if o.flags & (BTP_DELETED | BTP_HALF_DEAD) or compare(page, P_HIKEY, key, scantid) >= 1:
            if steps is not None:
                steps.append(Step(blkno, "moveright", P_HIKEY, []))
            blkno = o.next
            continue
        return blkno


def search(read, key, scantid=None, steps=None):
    """_bt_search(): from the root the metapage names, at each level move
    right if need be, then binary-search the page for the downlink to
    follow. Returns the leaf's block number, the offset _bt_binsrch()
    gives there, and the stack of (block, offset) pairs on the way down,
    leaf's parent last. read(blkno) returns a Page. steps, if a list, gets
    a Step for every page visited."""
    meta = get_meta(read(BTREE_METAPAGE))
    if meta.root == P_NONE:
        return None, None, []
    blkno, stack = meta.fastroot, []
    while True:
        blkno = moveright(read, blkno, key, scantid, steps)
        page = read(blkno)
        probes = []
        offnum = binsrch(page, key, scantid, probes)
        if is_leaf(opaque(page)):
            if steps is not None:
                steps.append(Step(blkno, "leaf", offnum, probes))
            return blkno, offnum, stack
        if steps is not None:
            steps.append(Step(blkno, "descend", offnum, probes))
        stack.append((blkno, offnum))
        blkno = downlink(page.get_item(offnum))


__all__ = ["form_tuple", "is_pivot", "is_posting", "natts", "key_of", "downlink", "heap_tid",
           "max_heap_tid", "n_posting", "posting_offset", "posting_tids", "set_natts", "set_downlink", "minus_infinity", "truncate", "describe",
           "Opaque", "opaque", "set_opaque", "is_leaf", "is_rightmost", "first_data_key",
           "pageinit", "Meta", "init_metapage", "get_meta", "set_meta", "add_item",
           "tuple_overwrite", "items", "Build", "build", "sort_add_tuple", "slide_left",
           "compare", "binsrch_posting", "binsrch", "Step", "moveright", "search"]
