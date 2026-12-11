"""Inserting into a B-tree and splitting its pages, as PostgreSQL 19's
nbtinsert.c and nbtsplitloc.c do (lesson 18).

An insert searches for the leaf its key belongs on (lesson 17's search(),
with the new tuple's heap TID as the last key column), and adds the tuple
there if it fits. If it does not, the page splits: a split point is
chosen (_bt_findsplitloc()), the items left of it stay on the page, the
rest move to a new page to its right, and the left page gets a new high
key. Then the parent gets a downlink to the new page, which may split
the parent in turn. A split of the root makes a new root one level up
(_bt_newlevel()).

Here:
  - Index: an index's pages, which grow at the end as PostgreSQL's do
    when no page is free for reuse (_bt_allocbuf());
  - doinsert(): _bt_doinsert() for an index that is not unique,
    including the first insert into an empty index, which makes the root
    (_bt_getroot());
  - insert_on_page(), split(), insert_parent(), new_level(): their
    namesakes in nbtinsert.c, for leaf and internal pages;
  - find_split_loc(): _bt_findsplitloc()'s default strategy, with
    PostgreSQL's own quicksort (pg_qsort()), since the order it leaves
    equal candidates in decides between them.

Before a leaf splits, doinsert() tries bottom-up deletion and
deduplication (btdedup.py, lesson 19), and a new tuple whose heap TID
falls inside a posting list splits the posting list (INSERT_POST).

Not here: unique indexes (_bt_check_unique()), the rightmost-leaf
fastpath of _bt_search_insert() (which saves the descent but writes the
same pages), splitting a page that holds posting lists (split() raises),
the many-duplicates and single-value split strategies for pages of equal
keys (find_split_loc() raises), incomplete splits left by a crash,
concurrent inserts, and WAL.
"""

from typing import NamedTuple

from .btdedup import delete_or_dedup_one_page, swap_posting
from .btree import (BTP_HAS_GARBAGE, BTP_INCOMPLETE_SPLIT, BTP_LEAF, BTP_ROOT, BTP_SPLIT_END,
                    BTREE_DEFAULT_FILLFACTOR, BTREE_METAPAGE, BTREE_NONLEAF_FILLFACTOR,
                    NKEYATTS, P_FIRSTKEY, P_HIKEY, P_NONE, SIZE_OF_BT_OPAQUE, SIZE_OF_ITUP,
                    SIZE_OF_TID, add_item, binsrch, binsrch_posting, compare, downlink,
                    first_data_key, form_tuple, get_meta, is_leaf, is_posting, is_rightmost,
                    key_of, keep_natts, minus_infinity, opaque, pageinit, search, set_downlink,
                    set_meta, set_opaque, truncate, tuple_size, with_tid)
from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, Page, maxalign


class Index:
    """An index's pages by block number. alloc() extends the file by one
    page, as _bt_allocbuf() does when the free space map has no page to
    reuse (tinypg deletes no pages, so it never has). on_event, if given,
    is called as on_event(kind, **details) for each insert ("insert"),
    split ("split") and new root ("newroot"), in the order PostgreSQL
    writes their WAL records, with the blocks each touched."""

    def __init__(self, pages, on_event=None):
        self.pages = {blkno: Page(bytes(p.data)) for blkno, p in pages.items()}
        self.nblocks = max(self.pages) + 1
        self.on_event = on_event or (lambda kind, **details: None)

    def read(self, blkno):
        return self.pages[blkno]

    def meta(self):
        return get_meta(self.pages[BTREE_METAPAGE])

    def alloc(self):
        blkno = self.nblocks
        self.nblocks += 1
        page = Page()
        pageinit(page)
        self.pages[blkno] = page
        return blkno, page


def doinsert(index, key, heap_tid, index_unchanged=False, dead=None):
    """_bt_doinsert() for an index that is not unique: the insertion scan
    key is the new tuple's key and heap TID, so the search finds the one
    place the tuple can go. If the leaf has no room, _bt_findinsertloc()
    tries deletion and deduplication first; index_unchanged is the
    executor's hint that the row comes from an UPDATE that did not change
    this index's key, and dead(tid) says whether a heap TID's row version
    is dead to every snapshot (for bottom-up deletion)."""
    itup = form_tuple(key, heap_tid)
    itemsz = maxalign(tuple_size(itup))
    if index.meta().root == P_NONE:
        make_root(index)
    blkno, offnum, stack = search(index.read, key, heap_tid)
    page = index.read(blkno)
    if page.free_space() < itemsz:
        delete_or_dedup_one_page(
            page, itup, itemsz, index_unchanged, dead,
            on_delete=lambda deleted, updated, explain: index.on_event(
                "delete", blkno=blkno, deleted=deleted, updated=updated, explain=explain),
            on_dedup=lambda nintervals: index.on_event("dedup", blkno=blkno,
                                                       nintervals=nintervals))
    offnum, postingoff = binsrch_insert(page, key, heap_tid)
    insert_on_page(index, blkno, None, stack, itup, itemsz, offnum, postingoff=postingoff)


def binsrch_insert(page, key, heap_tid):
    """_bt_binsrch_insert() without cached bounds: the first item at or
    after the new tuple's place, and, if that item is a posting list whose
    TID range holds the new tuple's TID, where in the list it goes
    (postingoff, else 0)."""
    offnum = binsrch(page, key, heap_tid)
    if offnum <= page.max_offset() and compare(page, offnum, key, heap_tid) == 0:
        return offnum, binsrch_posting(page.get_item(offnum), heap_tid)
    return offnum, 0


def make_root(index):
    """_bt_getroot() when the metapage names no root, as after CREATE
    INDEX on an empty table: a new page that is both a leaf and the root."""
    blkno, page = index.alloc()
    set_opaque(page, prev=P_NONE, next=P_NONE, level=0, flags=BTP_LEAF | BTP_ROOT, cycleid=0)
    set_meta(index.pages[BTREE_METAPAGE], root=blkno, level=0, fastroot=blkno, fastlevel=0,
             last_cleanup_num_delpages=0, last_cleanup_num_heap_tuples=-1.0)
    index.on_event("newroot", blkno=blkno, level=0, lblkno=None)


def insert_on_page(index, blkno, cblkno, stack, itup, itemsz, newitemoff, split_only_page=False,
                   postingoff=0):
    """_bt_insertonpg(): add itup at newitemoff if it fits; otherwise split
    the page and insert a downlink to the new right page into the parent.
    cblkno is the child whose split this insert finishes (None on a leaf);
    its BTP_INCOMPLETE_SPLIT flag is cleared. stack is the path from the
    root, the page's parent last. A postingoff splits the posting list at
    newitemoff (swap_posting()), and itup goes after it."""
    page = index.read(blkno)
    o = opaque(page)
    isleaf = is_leaf(o)
    isroot = bool(o.flags & BTP_ROOT)
    isonly = o.prev == P_NONE and o.next == P_NONE
    nposting = None
    if postingoff:
        oposting = page.get_item(newitemoff)
        if not is_posting(oposting):
            raise RuntimeError("table tid from new index tuple overlaps with invalid duplicate")
        itup, nposting = swap_posting(itup, oposting, postingoff)
        newitemoff += 1
    if page.free_space() < itemsz:
        if nposting is not None:
            raise NotImplementedError("a posting list split together with a page split")
        rblkno = split(index, blkno, cblkno, newitemoff, itemsz, itup)
        insert_parent(index, blkno, rblkno, stack, isroot, isonly)
        return
    if split_only_page:
        # The page was alone on its level, but not the root: only a fast
        # root below the true root, after page deletion, makes that.
        raise NotImplementedError("fast root below the true root")
    if nposting is not None:
        lp = page.item_id(newitemoff - 1)
        page.data[lp.off:lp.off + len(nposting)] = nposting
    if not add_item(page, itup[:tuple_size(itup)], newitemoff):
        raise RuntimeError(f"failed to add new item to block {blkno}")
    if not isleaf:
        child = index.read(cblkno)
        set_opaque(child, flags=opaque(child).flags & ~BTP_INCOMPLETE_SPLIT)
    index.on_event("insert", blkno=blkno, offnum=newitemoff, cblkno=cblkno,
                   posting=nposting is not None)


def split(index, blkno, cblkno, newitemoff, newitemsz, newitem):
    """_bt_split(): split page blkno, with newitem going in at newitemoff,
    into itself (left) and a new page (right). Both halves are written
    from scratch, items in order. The left page's new high key is the
    first item going right: on a leaf, truncated against the last item
    staying left (_bt_truncate()); on an internal page, as it is, and the
    right page stores that item's downlink as its minus infinity. Returns
    the right page's block number."""
    origpage = index.read(blkno)
    oo = opaque(origpage)
    isleaf, isrightmost = is_leaf(oo), is_rightmost(oo)
    maxoff = origpage.max_offset()
    if any(is_posting(origpage.get_item(n)) for n in range(first_data_key(oo), maxoff + 1)):
        raise NotImplementedError("splitting a page that holds posting lists")
    explain = {}
    firstrightoff, newitemonleft = find_split_loc(origpage, newitemoff, newitemsz, newitem,
                                                  explain=explain)

    left = Page()
    pageinit(left)
    flags = oo.flags & ~(BTP_ROOT | BTP_SPLIT_END | BTP_HAS_GARBAGE)
    set_opaque(left, prev=oo.prev, next=P_NONE, level=oo.level,
               flags=flags | BTP_INCOMPLETE_SPLIT, cycleid=0)

    if not newitemonleft and newitemoff == firstrightoff:
        firstright = newitem
    else:
        firstright = origpage.get_item(firstrightoff)
    if isleaf:
        if newitemonleft and newitemoff == firstrightoff:
            lastleft = newitem
        else:
            lastleft = origpage.get_item(firstrightoff - 1)
        lefthighkey = truncate(lastleft, firstright)
    else:
        lefthighkey = firstright
    pgaddtup(left, lefthighkey, P_HIKEY, False)
    afterleftoff = P_HIKEY + 1

    rblkno, right = index.alloc()
    set_opaque(left, next=rblkno)
    set_opaque(right, prev=blkno, next=oo.next, level=oo.level, flags=flags, cycleid=0)
    afterrightoff = P_HIKEY
    if not isrightmost:
        pgaddtup(right, origpage.get_item(P_HIKEY), P_HIKEY, False)
        afterrightoff += 1
    minusinfoff = None if isleaf else afterrightoff

    for i in range(first_data_key(oo), maxoff + 1):
        dataitem = origpage.get_item(i)
        if i == newitemoff:
            if newitemonleft:
                pgaddtup(left, newitem, afterleftoff, False)
                afterleftoff += 1
            else:
                pgaddtup(right, newitem, afterrightoff, afterrightoff == minusinfoff)
                afterrightoff += 1
        if i < firstrightoff:
            pgaddtup(left, dataitem, afterleftoff, False)
            afterleftoff += 1
        else:
            pgaddtup(right, dataitem, afterrightoff, afterrightoff == minusinfoff)
            afterrightoff += 1
    if newitemoff > maxoff:
        pgaddtup(right, newitem, afterrightoff, afterrightoff == minusinfoff)

    if not isrightmost:
        sibling = index.read(oo.next)
        if opaque(sibling).prev != blkno:
            raise RuntimeError("right sibling's left-link doesn't match")
        set_opaque(sibling, prev=rblkno)
    origpage.data[:] = left.data
    if not isleaf:
        child = index.read(cblkno)
        set_opaque(child, flags=opaque(child).flags & ~BTP_INCOMPLETE_SPLIT)
    index.on_event("split", blkno=blkno, rblkno=rblkno, level=oo.level,
                   firstrightoff=firstrightoff, newitemoff=newitemoff,
                   newitemonleft=newitemonleft, highkey=key_of(lefthighkey),
                   sibling=None if isrightmost else oo.next, cblkno=cblkno, explain=explain)
    return rblkno


def pgaddtup(page, itup, offnum, newfirstdataitem):
    """_bt_pgaddtup(): add an item during a split. The first data item of
    a new right internal page becomes minus infinity, keeping its
    downlink."""
    if newfirstdataitem:
        itup = minus_infinity(itup)
    if not add_item(page, itup, offnum):
        raise RuntimeError("failed to add item while splitting")


def insert_parent(index, blkno, rblkno, stack, isroot, isonly):
    """_bt_insert_parent(): a downlink to the new right page goes into the
    parent, right after the left page's. Its key is the left page's new
    high key, a lower bound for everything on the right page. When the
    root split, there is no parent: make a new root."""
    if isroot:
        new_level(index, blkno, rblkno)
        return
    if not stack:
        # Another backend split the root since we read it; tinypg inserts
        # one tuple at a time.
        raise NotImplementedError("concurrent root split")
    page = index.read(blkno)
    ritem = page.get_item(P_HIKEY)
    new_item = set_downlink(ritem[:tuple_size(ritem)], rblkno)
    pblkno, poffnum = get_stack_buf(index, stack[-1], blkno)
    insert_on_page(index, pblkno, blkno, stack[:-1], new_item, maxalign(tuple_size(new_item)),
                   poffnum + 1, isonly)


def get_stack_buf(index, entry, child):
    """_bt_getstackbuf(): find the parent's downlink to child, starting
    where the descent left it, scanning right then left, and moving right
    along the level if the parent has split since. Returns (block, offset)."""
    blkno, start = entry
    while True:
        page = index.read(blkno)
        o = opaque(page)
        minoff, maxoff = first_data_key(o), page.max_offset()
        start = max(start, minoff)
        if start > maxoff:
            start = maxoff + 1
        for offnum in list(range(start, maxoff + 1)) + list(range(start - 1, minoff - 1, -1)):
            if downlink(page.get_item(offnum)) == child:
                return blkno, offnum
        if is_rightmost(o):
            raise RuntimeError("failed to re-find parent key")
        blkno, start = o.next, 0


def new_level(index, lblkno, rblkno):
    """_bt_newlevel(): a new root one level up, with two downlinks: minus
    infinity to the old root (now the left page), and the left page's
    high key to the right page. The metapage names it."""
    rootblkno, root = index.alloc()
    lpage = index.read(lblkno)
    lo = opaque(lpage)
    left_item = minus_infinity(with_tid(bytes(SIZE_OF_ITUP), lblkno, 0))
    hikey = lpage.get_item(P_HIKEY)
    right_item = set_downlink(hikey, rblkno)
    level = lo.level + 1
    set_opaque(root, prev=P_NONE, next=P_NONE, flags=BTP_ROOT, level=level, cycleid=0)
    set_meta(index.pages[BTREE_METAPAGE], root=rootblkno, level=level, fastroot=rootblkno,
             fastlevel=level)
    if not (add_item(root, left_item, P_HIKEY) and add_item(root, right_item, P_FIRSTKEY)):
        raise RuntimeError("failed to fill the new root")
    set_opaque(lpage, flags=lo.flags & ~BTP_INCOMPLETE_SPLIT)
    index.on_event("newroot", blkno=rootblkno, level=level, lblkno=lblkno)


# -- choosing the split point: nbtsplitloc.c --

class SplitPoint(NamedTuple):
    """A legal place to split: the free space it leaves on each side,
    the first item of the old page that goes right, and which side the
    new item goes to. curdelta is its distance from the ideal."""
    curdelta: int
    leftfree: int
    rightfree: int
    firstrightoff: int
    newitemonleft: bool


LEAF_SPLIT_DISTANCE = 0.050
INTERNAL_SPLIT_DISTANCE = 0.075


def find_split_loc(origpage, newitemoff, newitemsz, newitem,
                   fillfactor=BTREE_DEFAULT_FILLFACTOR, explain=None):
    """_bt_findsplitloc(): list every point between two items (counting the
    new item as on the page) where both halves fit, sort them by how far
    each is from the target balance, and among the closest few pick the
    one whose new high key needs fewest key columns. The target: the
    rightmost page of a level keeps its left half fillfactor percent full
    (70 on internal pages), so that ascending inserts leave full pages
    behind; any other page splits so that both halves have equal free
    space. Returns (firstrightoff, newitemonleft). explain, if a dict,
    gets the numbers behind the choice."""
    o = opaque(origpage)
    maxoff = origpage.max_offset()
    leftspace = rightspace = BLCKSZ - SIZE_OF_PAGE_HEADER - maxalign(SIZE_OF_BT_OPAQUE)
    if not is_rightmost(o):
        rightspace -= maxalign(origpage.item_id(P_HIKEY).len) + SIZE_OF_ITEM_ID
    h = origpage.header()
    olddataitemstotal = rightspace - (h.upper - h.lower)       # PageGetExactFreeSpace()
    newitemsz += SIZE_OF_ITEM_ID
    isleaf, isrightmost = is_leaf(o), is_rightmost(o)

    splits = []
    minfirstrightsz = None

    def record(firstrightoff, newitemonleft, olddataitemstoleft, firstrightsz):
        """_bt_recsplitloc(): keep the split if both halves fit."""
        nonlocal minfirstrightsz
        if firstrightoff == newitemoff and not newitemonleft:
            firstrightsz = newitemsz
        leftfree = leftspace - olddataitemstoleft
        rightfree = rightspace - (olddataitemstotal - olddataitemstoleft)
        # firstright becomes the left page's high key; on a leaf, assume
        # suffix truncation will have to add a heap TID to it.
        if isleaf:
            leftfree -= firstrightsz + maxalign(SIZE_OF_TID)
        else:
            leftfree -= firstrightsz
        if newitemonleft:
            leftfree -= newitemsz
        else:
            rightfree -= newitemsz
        # On an internal page firstright's key goes away: minus infinity.
        if not isleaf:
            rightfree += firstrightsz - (maxalign(SIZE_OF_ITUP) + SIZE_OF_ITEM_ID)
        if leftfree >= 0 and rightfree >= 0:
            minfirstrightsz = firstrightsz if minfirstrightsz is None \
                else min(minfirstrightsz, firstrightsz)
            splits.append(SplitPoint(0, leftfree, rightfree, firstrightoff, newitemonleft))

    olddataitemstoleft = 0
    for offnum in range(first_data_key(o), maxoff + 1):
        itemsz = maxalign(origpage.item_id(offnum).len) + SIZE_OF_ITEM_ID
        if offnum < newitemoff:
            record(offnum, False, olddataitemstoleft, itemsz)
        elif offnum > newitemoff:
            record(offnum, True, olddataitemstoleft, itemsz)
        else:
            record(offnum, False, olddataitemstoleft, itemsz)
            record(offnum, True, olddataitemstoleft, itemsz)
        olddataitemstoleft += itemsz
    if newitemoff > maxoff:
        record(newitemoff, False, olddataitemstotal, 0)
    if not splits:
        raise RuntimeError("could not find a feasible split point")

    if not isleaf:
        usemult, fillfactormult = isrightmost, BTREE_NONLEAF_FILLFACTOR / 100.0
    elif isrightmost:
        usemult, fillfactormult = True, fillfactor / 100.0
    else:
        # _bt_afternewitemoff() looks for ascending inserts within groups
        # of a multi-column index; with one key column it says no.
        assert NKEYATTS == 1
        usemult, fillfactormult = False, 0.50

    leftpage, rightpage = splits[0], splits[-1]
    delta_sort_splits(splits, fillfactormult, usemult)
    interval = default_interval(splits, olddataitemstotal, isleaf)

    if isleaf:
        lo_split, hi_split = interval_edges(splits, interval, newitemoff)
        perfectpenalty = keep_natts(split_lastleft(origpage, lo_split, newitemoff, newitem),
                                    split_firstright(origpage, hi_split, newitemoff, newitem))
        if perfectpenalty > NKEYATTS:
            # _bt_strategy() would switch to the many-duplicates or
            # single-value strategy, for equal keys; tinypg has neither.
            raise NotImplementedError("split among equal keys")
    else:
        perfectpenalty = minfirstrightsz

    best, bestpenalty = 0, None
    for i in range(min(interval, len(splits))):
        s = splits[i]
        if isleaf:
            penalty = keep_natts(split_lastleft(origpage, s, newitemoff, newitem),
                                 split_firstright(origpage, s, newitemoff, newitem))
        elif not s.newitemonleft and s.firstrightoff == newitemoff:
            penalty = newitemsz
        else:
            penalty = maxalign(origpage.item_id(s.firstrightoff).len) + SIZE_OF_ITEM_ID
        if bestpenalty is None or penalty < bestpenalty:
            best, bestpenalty = i, penalty
        if penalty <= perfectpenalty:
            break
    final = splits[best]
    if explain is not None:
        explain.update(candidates=len(splits), interval=interval, usemult=usemult,
                       fillfactormult=fillfactormult, chosen=final,
                       first=leftpage, last=rightpage)
    return final.firstrightoff, final.newitemonleft


def delta_sort_splits(splits, fillfactormult, usemult):
    """_bt_deltasortsplits(): each split's distance from the target, as
    an int16 (C truncates toward zero, as int() does), then sort by it
    with pg_qsort(), which is not stable."""
    for i, s in enumerate(splits):
        if usemult:
            delta = int(fillfactormult * s.leftfree - (1.0 - fillfactormult) * s.rightfree)
        else:
            delta = s.leftfree - s.rightfree
        splits[i] = s._replace(curdelta=abs(delta))
    pg_qsort(splits, lambda a, b: (a.curdelta > b.curdelta) - (a.curdelta < b.curdelta))


def default_interval(splits, olddataitemstotal, isleaf):
    """_bt_defaultinterval(): how many of the sorted splits to consider:
    those whose free space on each side is within 5 percent (7.5 on
    internal pages) of the data on the page of the best balanced one."""
    distance = LEAF_SPLIT_DISTANCE if isleaf else INTERNAL_SPLIT_DISTANCE
    tolerance = int(olddataitemstotal * distance)
    best = splits[0]
    for i in range(1, len(splits)):
        s = splits[i]
        if (s.leftfree < best.leftfree - tolerance or s.rightfree < best.rightfree - tolerance
                or s.leftfree > best.leftfree + tolerance
                or s.rightfree > best.rightfree + tolerance):
            return i
    return len(splits)


def interval_edges(splits, interval, newitemoff):
    """_bt_interval_edges(): the leftmost and rightmost split points in the
    interval, in page order."""
    deltaoptimal = splits[0]
    left = right = None
    for i in range(min(interval, len(splits)) - 1, -1, -1):
        d = splits[i]
        if d.firstrightoff < deltaoptimal.firstrightoff:
            left = left or d
        elif d.firstrightoff > deltaoptimal.firstrightoff:
            right = right or d
        elif not d.newitemonleft and deltaoptimal.newitemonleft:
            left = left or d
        elif d.newitemonleft and not deltaoptimal.newitemonleft:
            right = right or d
        else:
            left = left or d
            right = right or d
        if left and right:
            return left, right
    raise AssertionError("no interval edges")


def split_lastleft(origpage, s, newitemoff, newitem):
    if s.newitemonleft and s.firstrightoff == newitemoff:
        return newitem
    return origpage.get_item(s.firstrightoff - 1)


def split_firstright(origpage, s, newitemoff, newitem):
    if not s.newitemonleft and s.firstrightoff == newitemoff:
        return newitem
    return origpage.get_item(s.firstrightoff)


def pg_qsort(a, cmp, lo=0, n=None):
    """pg_qsort() (src/include/lib/sort_template.h), in place on list a:
    Bentley and McIlroy's quicksort with insertion sort below 7 elements
    and an early return for sorted input. Equal elements end up in
    whatever order the partitioning leaves them, which tinypg needs to
    match to choose the same split."""
    if n is None:
        n = len(a)

    def swap(i, j):
        a[i], a[j] = a[j], a[i]

    def swapn(i, j, k):
        for m in range(k):
            swap(i + m, j + m)

    def med3(i, j, k):
        if cmp(a[i], a[j]) < 0:
            return j if cmp(a[j], a[k]) < 0 else (k if cmp(a[i], a[k]) < 0 else i)
        return j if cmp(a[j], a[k]) > 0 else (i if cmp(a[i], a[k]) < 0 else k)

    while True:
        if n < 7:
            for pm in range(lo + 1, lo + n):
                pl = pm
                while pl > lo and cmp(a[pl - 1], a[pl]) > 0:
                    swap(pl, pl - 1)
                    pl -= 1
            return
        if all(cmp(a[i - 1], a[i]) <= 0 for i in range(lo + 1, lo + n)):
            return
        pm = lo + n // 2
        if n > 7:
            pl, pn = lo, lo + n - 1
            if n > 40:
                d = n // 8
                pl = med3(pl, pl + d, pl + 2 * d)
                pm = med3(pm - d, pm, pm + d)
                pn = med3(pn - 2 * d, pn - d, pn)
            pm = med3(pl, pm, pn)
        swap(lo, pm)
        pa = pb = lo + 1
        pc = pd = lo + n - 1
        while True:
            while pb <= pc:
                r = cmp(a[pb], a[lo])
                if r > 0:
                    break
                if r == 0:
                    swap(pa, pb)
                    pa += 1
                pb += 1
            while pb <= pc:
                r = cmp(a[pc], a[lo])
                if r < 0:
                    break
                if r == 0:
                    swap(pc, pd)
                    pd -= 1
                pc -= 1
            if pb > pc:
                break
            swap(pb, pc)
            pb += 1
            pc -= 1
        pn = lo + n
        d1 = min(pa - lo, pb - pa)
        swapn(lo, pb - d1, d1)
        d1 = min(pd - pc, pn - pd - 1)
        swapn(pb, pn - d1, d1)
        d1, d2 = pb - pa, pd - pc
        if d1 <= d2:
            pg_qsort(a, cmp, lo, d1)
            lo, n = pn - d2, d2
        else:
            pg_qsort(a, cmp, pn - d2, d2)
            n = d1


__all__ = ["Index", "doinsert", "make_root", "insert_on_page", "split", "insert_parent",
           "new_level", "find_split_loc", "pg_qsort"]
