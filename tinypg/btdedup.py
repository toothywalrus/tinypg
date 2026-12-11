"""Making room on a full B-tree leaf without splitting it, as PostgreSQL
19's nbtdedup.c, nbtinsert.c, nbtpage.c and heapam.c do (lesson 19).

When a new tuple does not fit on its leaf, _bt_delete_or_dedup_one_page()
tries, in order:
  - simple deletion of items marked LP_DEAD (not here: tinypg never marks
    them, so it raises if it meets one);
  - bottom-up deletion, when the insert comes from an UPDATE that left
    the index's key unchanged: the page's duplicates hint at old row
    versions, and the table is asked which of them no snapshot can see
    any more (bottomup_pass(), delitems_delete_check(), and
    index_delete_tuples() for the heap's side);
  - deduplication: runs of equal keys become posting list tuples, one
    key and many heap TIDs (dedup_pass(), with the single-value strategy
    for a page of one key).
If none of them frees enough, the page splits (lesson 18).

The table's side of bottom-up deletion is ported for the order it visits
heap blocks in and when it stops; whether a row version is dead is a
function the caller passes (dead(tid)), where PostgreSQL reads the heap
page and asks heap_hot_search_buffer() with a snapshot that sees
everything not yet removable.

Also here: a new tuple whose heap TID falls inside a posting list's range
splits it (swap_posting()). Not here: posting lists in page splits, unique
indexes, and the snapshotConflictHorizon a DELETE record carries.
"""

from typing import NamedTuple

from .btree import (BT_IS_POSTING, BTP_HAS_GARBAGE, INDEX_ALT_TID_MASK, INDEX_SIZE_MASK,
                    P_HIKEY, SIZE_OF_BT_OPAQUE, SIZE_OF_TID, add_item, first_data_key, info,
                    is_posting, is_rightmost, key_of, max_heap_tid, opaque, pack_tid,
                    posting_offset, posting_tids, set_item_id, set_opaque, tid_of,
                    tuple_overwrite, tuple_size, with_info, with_tid)
from .page import BLCKSZ, LP_DEAD, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, Page, maxalign
from .prune import compactify_tuples

# BTMaxItemSize for 8 KB pages: a third of the page, less a heap TID.
BT_MAX_ITEM_SIZE = (BLCKSZ - maxalign(SIZE_OF_PAGE_HEADER + 3 * SIZE_OF_ITEM_ID)
                    - SIZE_OF_BT_OPAQUE) // 3 // 8 * 8 - maxalign(SIZE_OF_TID)   # 2704
BTREE_SINGLEVAL_FILLFACTOR = 96
BOTTOMUP_MAX_NBLOCKS = 6
BOTTOMUP_TOLERANCE_NBLOCKS = 3


# -- posting list tuples (nbtdedup.c) --

def form_posting(base, htids):
    """_bt_form_posting(): base's key with htids (sorted, unique) as its
    posting list, which starts at a MAXALIGNed offset; one TID makes a
    plain tuple."""
    keysize = posting_offset(base) if is_posting(base) else tuple_size(base)
    if len(htids) == 1:
        t = bytearray(base[:keysize])
        t[:] = with_info(t, (info(t) & ~INDEX_SIZE_MASK & ~INDEX_ALT_TID_MASK) | keysize)
        return with_tid(t, *htids[0])
    newsize = maxalign(keysize + len(htids) * SIZE_OF_TID)
    t = bytearray(newsize)
    t[:keysize] = base[:keysize]
    t[:] = with_info(t, (info(t) & ~INDEX_SIZE_MASK) | newsize | INDEX_ALT_TID_MASK)
    t[:] = with_tid(t, keysize, len(htids) | BT_IS_POSTING)
    for i, h in enumerate(htids):
        t[keysize + i * SIZE_OF_TID:keysize + (i + 1) * SIZE_OF_TID] = pack_tid(h)
    return bytes(t)


def update_posting(itup, deletetids):
    """_bt_update_posting(): itup without the TIDs at positions
    deletetids."""
    tids = [h for i, h in enumerate(posting_tids(itup)) if i not in set(deletetids)]
    return form_posting(itup, tids)


def swap_posting(newitem, oposting, postingoff):
    """_bt_swap_posting(): newitem's TID goes into oposting at postingoff,
    the TIDs after it move up one, and the last TID falls off into
    newitem, which then goes right after the posting list. Returns
    (newitem, the new posting list), the latter the same size as the
    old."""
    tids = posting_tids(oposting)
    if not 0 < postingoff < len(tids):
        raise RuntimeError(f"posting list tuple with {len(tids)} items cannot be split at"
                           f" offset {postingoff}")
    newtid = tid_of(newitem)
    nposting = bytearray(oposting)
    pos = posting_offset(oposting)
    shifted = tids[:postingoff] + [newtid] + tids[postingoff:-1]
    for i, h in enumerate(shifted):
        nposting[pos + i * SIZE_OF_TID:pos + (i + 1) * SIZE_OF_TID] = pack_tid(h)
    return with_tid(newitem, *max_heap_tid(oposting)), bytes(nposting)


# -- deduplication (nbtdedup.c) --

class _State:
    """BTDedupStateData: the pending posting list (base tuple, its TIDs,
    how many items it replaces and their size) and the intervals made."""

    def __init__(self, maxpostingsize):
        self.deduplicate = True
        self.nmaxitems = 0
        self.maxpostingsize = maxpostingsize
        self.base = None
        self.baseoff = None
        self.basetupsize = 0
        self.htids = []
        self.nitems = 0
        self.phystupsize = 0
        self.intervals = []          # (baseoff, nitems) of each posting list formed


def _start_pending(state, base, baseoff):
    """_bt_dedup_start_pending()"""
    state.htids = posting_tids(base)
    state.basetupsize = posting_offset(base) if is_posting(base) else tuple_size(base)
    state.nitems = 1
    state.base = base
    state.baseoff = baseoff
    state.phystupsize = maxalign(tuple_size(base)) + SIZE_OF_ITEM_ID


def _save_htid(state, itup):
    """_bt_dedup_save_htid(): add itup's TIDs to the pending posting list,
    unless that would make it bigger than maxpostingsize."""
    htids = posting_tids(itup)
    if maxalign(state.basetupsize + (len(state.htids) + len(htids)) * SIZE_OF_TID) \
            > state.maxpostingsize:
        if len(state.htids) > 50:
            state.nmaxitems += 1
        return False
    state.nitems += 1
    state.htids = state.htids + htids
    state.phystupsize += maxalign(tuple_size(itup)) + SIZE_OF_ITEM_ID
    return True


def _finish_pending(newpage, state):
    """_bt_dedup_finish_pending(): put the pending posting list on
    newpage (or the base tuple alone, if nothing joined it). Returns the
    space saved."""
    tupoff = newpage.max_offset() + 1
    if state.nitems == 1:
        add = state.base
        saving = 0
    else:
        add = form_posting(state.base, state.htids)
        state.intervals.append((state.baseoff, state.nitems))
        saving = state.phystupsize - (len(add) + SIZE_OF_ITEM_ID)
    if not add_item(newpage, add[:tuple_size(add)], tupoff):
        raise RuntimeError("deduplication failed to add tuple to page")
    state.htids, state.nitems, state.phystupsize = [], 0, 0
    return saving


def _do_singleval(page, minoff, newitem):
    """_bt_do_singleval(): the new item's key equals the page's first and
    last data items'."""
    k = key_of(newitem)
    return key_of(page.get_item(minoff)) == k and key_of(page.get_item(page.max_offset())) == k


def _singleval_fillfactor(state, newitemsz):
    """_bt_singleval_fillfactor(): lower maxpostingsize by the free space
    nbtsplitloc.c's single-value split leaves on the left (4 percent)."""
    leftfree = BLCKSZ - SIZE_OF_PAGE_HEADER - maxalign(SIZE_OF_BT_OPAQUE)
    leftfree -= newitemsz + maxalign(SIZE_OF_TID)
    reduction = int(leftfree * ((100 - BTREE_SINGLEVAL_FILLFACTOR) / 100.0))
    state.maxpostingsize = state.maxpostingsize - reduction \
        if state.maxpostingsize > reduction else 0


def dedup_pass(page, newitem, newitemsz, bottomupdedup):
    """_bt_dedup_pass(): rewrite the leaf with every run of equal keys
    merged into posting lists of at most maxpostingsize bytes (a sixth of
    a page, 1352). On a page of one key, when the new item has it too and
    the pass is not after a bottom-up pass, the single-value strategy
    stops merging after the sixth full-size posting list, and makes the
    sixth smaller. Returns the number of posting lists formed
    (nintervals); 0 leaves the page as it was."""
    newitemsz += SIZE_OF_ITEM_ID
    state = _State(min(BT_MAX_ITEM_SIZE // 2, INDEX_SIZE_MASK))
    o = opaque(page)
    minoff, maxoff = first_data_key(o), page.max_offset()
    singlevalstrat = False if bottomupdedup else _do_singleval(page, minoff, newitem)

    newpage = Page()
    newpage.init(SIZE_OF_BT_OPAQUE)
    special = page.header().special
    newpage.data[special:] = page.data[special:]
    if not is_rightmost(o):
        hikey = page.get_item(P_HIKEY)
        if not add_item(newpage, hikey, P_HIKEY):
            raise RuntimeError("deduplication failed to add highkey")

    for offnum in range(minoff, maxoff + 1):
        if page.item_id(offnum).flags == LP_DEAD:
            raise RuntimeError("an LP_DEAD item should have been deleted first")
        itup = page.get_item(offnum)
        if offnum == minoff:
            _start_pending(state, itup, offnum)
        elif state.deduplicate and key_of(state.base) == key_of(itup) and _save_htid(state, itup):
            pass
        else:
            _finish_pending(newpage, state)
            if singlevalstrat:
                if state.nmaxitems == 5:
                    _singleval_fillfactor(state, newitemsz)
                elif state.nmaxitems == 6:
                    state.deduplicate = False
                    singlevalstrat = False
            _start_pending(state, itup, offnum)
    _finish_pending(newpage, state)

    if not state.intervals:
        return 0
    if o.flags & BTP_HAS_GARBAGE:
        set_opaque(newpage, flags=o.flags & ~BTP_HAS_GARBAGE)
    page.data[:] = newpage.data
    return len(state.intervals)


# -- bottom-up deletion (nbtdedup.c, nbtpage.c) --

class Status:
    """TM_IndexStatus: the leaf item a TID came from, and what the table
    says about it."""

    def __init__(self, idxoffnum, promising, freespace):
        self.idxoffnum = idxoffnum
        self.knowndeletable = False
        self.promising = promising
        self.freespace = freespace


class DeleteOp(NamedTuple):
    """TM_IndexDeleteOp: deltids as [heap TID, id] pairs, status by id."""
    deltids: list
    status: list
    bottomup: bool
    bottomupfreespace: int


def _bottomupdel_finish_pending(page, state, delstate):
    """_bt_bottomupdel_finish_pending(): hand the pending run's TIDs to
    the table. A plain tuple in a run of duplicates is promising; of a
    posting list in such a run, only the first or last TID, whichever is
    in the same heap block as its middle one."""
    dupinterval = state.nitems > 1
    for i in range(state.nitems):
        offnum = state.baseoff + i
        itup = page.get_item(offnum)
        if not is_posting(itup):
            delstate.status.append(Status(offnum, dupinterval,
                                          page.item_id(offnum).len + SIZE_OF_ITEM_ID))
            delstate.deltids.append([tid_of(itup), len(delstate.deltids)])
            continue
        tids = posting_tids(itup)
        firstpromising = lastpromising = False
        if dupinterval:
            minblk, midblk, maxblk = tids[0][0], tids[len(tids) // 2][0], tids[-1][0]
            firstpromising = minblk == midblk
            lastpromising = not firstpromising and midblk == maxblk
        for p, h in enumerate(tids):
            promising = (firstpromising and p == 0) or (lastpromising and p == len(tids) - 1)
            delstate.status.append(Status(offnum, promising, SIZE_OF_TID))
            delstate.deltids.append([h, len(delstate.deltids)])
    if dupinterval:
        state.intervals.append((state.baseoff, state.nitems))
    state.htids, state.nitems, state.phystupsize = [], 0, 0


def bottomup_pass(page, newitemsz, dead, on_delete=None, explain=None):
    """_bt_bottomupdel_pass(): collect every TID on the leaf, marking those
    in runs of duplicates promising, and have the table check them,
    aiming to free max(512 bytes, the new item). Returns True when the
    caller should not deduplicate: no duplicates were found, or at least
    max(341 bytes, the new item) is now free."""
    newitemsz += SIZE_OF_ITEM_ID
    state = _State(BLCKSZ)
    delstate = DeleteOp([], [], True, max(BLCKSZ // 16, newitemsz))
    o = opaque(page)
    minoff, maxoff = first_data_key(o), page.max_offset()
    for offnum in range(minoff, maxoff + 1):
        itup = page.get_item(offnum)
        if offnum == minoff:
            _start_pending(state, itup, offnum)
        elif key_of(state.base) == key_of(itup) and _save_htid(state, itup):
            pass
        else:
            _bottomupdel_finish_pending(page, state, delstate)
            _start_pending(state, itup, offnum)
    _bottomupdel_finish_pending(page, state, delstate)
    neverdedup = not state.intervals
    if explain is not None:
        explain.update(ntids=len(delstate.deltids), nintervals=len(state.intervals),
                       promising=sum(st.promising for st in delstate.status),
                       target=delstate.bottomupfreespace)
    delitems_delete_check(page, delstate, dead, on_delete, explain)
    if neverdedup:
        return True
    h = page.header()
    return h.upper - h.lower >= max(BLCKSZ // 24, newitemsz)


def delitems_delete_check(page, delstate, dead, on_delete=None, explain=None):
    """_bt_delitems_delete_check(): ask the table which TIDs can go
    (index_delete_tuples()), then delete the items all of whose TIDs can,
    and rewrite posting lists some of whose TIDs can. on_delete(deletable,
    updatable) is told what was done, as the DELETE record says it."""
    index_delete_tuples(delstate, dead, explain)
    delstate.deltids.sort(key=lambda d: d[1])
    if not delstate.deltids:
        return
    deletable, updatable, postingidxoffnum = [], [], None
    for i, (h, ident) in enumerate(delstate.deltids):
        st = delstate.status[ident]
        idxoffnum = st.idxoffnum
        if idxoffnum == postingidxoffnum:
            continue
        itup = page.get_item(idxoffnum)
        if not is_posting(itup):
            if st.knowndeletable:
                deletable.append(idxoffnum)
            continue
        postingidxoffnum = idxoffnum
        mine = {d[0] for d in delstate.deltids[i:]
                if delstate.status[d[1]].idxoffnum == idxoffnum
                and delstate.status[d[1]].knowndeletable}
        tids = posting_tids(itup)
        deletetids = [p for p, t in enumerate(tids) if t in mine]
        if not deletetids:
            continue
        if len(deletetids) == len(tids):
            deletable.append(idxoffnum)
        else:
            updatable.append((idxoffnum, deletetids))
    delitems_delete(page, deletable, updatable)
    if on_delete:
        on_delete(deletable, updatable)


def delitems_delete(page, deletable, updatable):
    """_bt_delitems_delete(): overwrite the updated posting lists, delete
    the deletable items, clear BTP_HAS_GARBAGE."""
    assert deletable or updatable
    for offnum, deletetids in updatable:
        tuple_overwrite(page, offnum, update_posting(page.get_item(offnum), deletetids))
    if deletable:
        page_index_multi_delete(page, deletable)
    set_opaque(page, flags=opaque(page).flags & ~BTP_HAS_GARBAGE)


# -- bufpage.c --

def page_index_tuple_delete(page, offnum):
    """PageIndexTupleDelete(): remove item offnum and its line pointer;
    the line pointers after it move down one, and the tuple data below it
    moves up by its size."""
    h = page.header()
    lp = page.item_id(offnum)
    size = maxalign(lp.len)
    pos = SIZE_OF_PAGE_HEADER + (offnum - 1) * SIZE_OF_ITEM_ID
    page.data[pos:h.lower - SIZE_OF_ITEM_ID] = page.data[pos + SIZE_OF_ITEM_ID:h.lower]
    if lp.off > h.upper:
        page.data[h.upper + size:lp.off + size] = page.data[h.upper:lp.off]
    page.set_header(upper=h.upper + size, lower=h.lower - SIZE_OF_ITEM_ID)
    if page.max_offset():                                   # !PageIsEmpty()
        for n in range(1, page.max_offset() + 1):
            other = page.item_id(n)
            if other.off <= lp.off:
                _set(page, n, other.off + size, other.flags, other.len)


def page_index_multi_delete(page, itemnos):
    """PageIndexMultiDelete(): with two items or fewer, one at a time from
    the last; else keep the other line pointers, packed, and compact the
    tuples they point at (compactify_tuples(), lesson 13)."""
    if len(itemnos) <= 2:
        for offnum in reversed(itemnos):
            page_index_tuple_delete(page, offnum)
        return
    h = page.header()
    kept, last, presorted = [], h.special, True
    drop = set(itemnos)
    for offnum in range(1, page.max_offset() + 1):
        if offnum in drop:
            continue
        lp = page.item_id(offnum)
        if last > lp.off:
            last = lp.off
        else:
            presorted = False
        kept.append(lp)
    for n, lp in enumerate(kept, start=1):
        _set(page, n, lp.off, lp.flags, lp.len)
    page.set_header(lower=SIZE_OF_PAGE_HEADER + len(kept) * SIZE_OF_ITEM_ID)
    if kept:
        compactify_tuples(page, [(n, lp.off, maxalign(lp.len)) for n, lp in
                                 enumerate(kept, start=1)], presorted)
    else:
        page.set_header(upper=h.special)


def _set(page, offnum, off, flags, length):
    set_item_id(page, offnum, off, length, flags)


# -- the table's side (heapam.c) --

def _nextpower2(n):
    """pg_nextpower2_32()"""
    p = 1
    while p < n:
        p <<= 1
    return p


def bottomup_sort_and_shrink(delstate, explain=None):
    """bottomup_sort_and_shrink(): group the TIDs by heap block, put the
    groups with the most promising TIDs first (counts rounded up to a
    power of two, at least 4; then more TIDs, rounded the same way; then
    lower block), and keep the first six groups. Returns how many of
    those, from the first, are favorable: each within 3 blocks of the
    one before."""
    groups = []                                    # [ifirsttid, ntids, npromisingtids]
    curblock = None
    for i, (h, ident) in enumerate(delstate.deltids):
        if h[0] != curblock:
            curblock = h[0]
            groups.append([i, 0, 0])
        groups[-1][1] += 1
        if delstate.status[ident].promising:
            groups[-1][2] += 1
    for g in groups:
        g[2] = 4 if g[2] <= 4 else _nextpower2(g[2])
    groups.sort(key=lambda g: (-g[2], -_nextpower2(g[1]), g[0]))
    groups = groups[:BOTTOMUP_MAX_NBLOCKS]
    nblocksfavorable, lastblock = 0, None
    for ifirst, _, _ in groups:
        block = delstate.deltids[ifirst][0][0]
        if lastblock is not None and not (lastblock - BOTTOMUP_TOLERANCE_NBLOCKS <= block
                                          <= lastblock + BOTTOMUP_TOLERANCE_NBLOCKS):
            break
        nblocksfavorable += 1
        lastblock = block
    if explain is not None:
        explain["groups"] = [(delstate.deltids[ifirst][0][0], ntids, sum(
            delstate.status[ident].promising for _, ident in delstate.deltids[ifirst:ifirst + ntids]))
            for ifirst, ntids, _ in groups]
        explain["favorable"] = nblocksfavorable
    reordered = []
    for ifirst, ntids, _ in groups:
        reordered += delstate.deltids[ifirst:ifirst + ntids]
    delstate.deltids[:] = reordered
    return nblocksfavorable


def index_delete_tuples(delstate, dead, explain=None):
    """heap_index_delete_tuples(): visit the TIDs' heap blocks in order and
    mark deletable each TID whose row version is dead to every snapshot
    (dead(tid)). For bottom-up deletion, blocks go in
    bottomup_sort_and_shrink()'s order, and the visits stop: after the
    block on which the freed space reached the target; or at a block that
    freed nothing; the target halves before each block that is not
    favorable. deltids is cut after its last deletable entry. explain, if
    a dict, gets the blocks in order and what each visit found."""
    delstate.deltids.sort(key=lambda d: d[0])
    nblocksfavorable = bottomup_sort_and_shrink(delstate, explain) if delstate.bottomup else 0
    visits = []
    finalndeltids = nblocksaccessed = 0
    curtarget, lastfreespace, actualfreespace = delstate.bottomupfreespace, 0, 0
    final_block = False
    blkno = None
    for i, (h, ident) in enumerate(delstate.deltids):
        st = delstate.status[ident]
        if blkno is None or h[0] != blkno:
            if delstate.bottomup:
                if final_block:
                    break
                if nblocksaccessed >= 1 and actualfreespace == lastfreespace:
                    break
                lastfreespace = actualfreespace
                if nblocksfavorable > 0:
                    nblocksfavorable -= 1
                else:
                    curtarget //= 2
            blkno = h[0]
            nblocksaccessed += 1
            visits.append([blkno, 0, actualfreespace, curtarget])
        if not st.knowndeletable:
            if not dead(h):
                continue
            st.knowndeletable = True
            visits[-1][1] += 1
            if delstate.bottomup:
                actualfreespace += st.freespace
                if actualfreespace >= curtarget:
                    final_block = True
        finalndeltids = i + 1
    del delstate.deltids[finalndeltids:]
    if explain is not None:
        free = 0
        for v in visits:                # [block, deletable TIDs, freed after it, target]
            free += sum(delstate.status[ident].freespace for h, ident in delstate.deltids
                        if h[0] == v[0] and delstate.status[ident].knowndeletable)
            v[2] = free
        explain["visits"] = visits


# -- the choice (nbtinsert.c) --

def delete_or_dedup_one_page(page, newitem, newitemsz, index_unchanged, dead,
                             on_delete=None, on_dedup=None):
    """_bt_delete_or_dedup_one_page() for an index that is not unique:
    bottom-up deletion if the insert is from an UPDATE that left the key
    unchanged (index_unchanged), returning if that freed enough; then
    deduplication."""
    o = opaque(page)
    if any(page.item_id(n).flags == LP_DEAD
           for n in range(first_data_key(o), page.max_offset() + 1)):
        raise NotImplementedError("simple deletion of LP_DEAD items")
    explain = {}
    if index_unchanged and bottomup_pass(
            page, newitemsz, dead,
            on_delete and (lambda deletable, updatable: on_delete(deletable, updatable, explain)),
            explain):
        return
    nintervals = dedup_pass(page, newitem, newitemsz, index_unchanged)
    if nintervals and on_dedup:
        on_dedup(nintervals)


__all__ = ["BT_MAX_ITEM_SIZE", "form_posting", "update_posting", "swap_posting", "dedup_pass",
           "Status", "DeleteOp", "bottomup_pass", "delitems_delete_check", "delitems_delete",
           "page_index_tuple_delete", "page_index_multi_delete", "bottomup_sort_and_shrink",
           "index_delete_tuples", "delete_or_dedup_one_page"]
