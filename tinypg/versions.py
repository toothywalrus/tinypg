"""Row versions: what UPDATE and DELETE write into a heap page (lesson 10).

An UPDATE doesn't change a row in place. heap_update() writes a new
version of it, with the updating transaction as its t_xmin, and marks the
old one: t_xmax becomes the updating transaction and t_ctid points at the
new version. A DELETE only marks: t_xmax, and t_ctid left pointing at the
tuple itself. Whether either takes effect is decided later, by the commit
log (lesson 9) and the reader's snapshot (lessons 11 and 12).

When the new version goes on the same page and no indexed column changed,
the update is HOT (heap-only tuple): the old version gets
HEAP_HOT_UPDATED, the new one HEAP_ONLY_TUPLE, and no index needs a new
entry (lesson 13).

Here: the t_infomask and t_infomask2 bits and their names
(heap_tuple_infomask_flags() in pageinspect prints the same), heap_update()
and heap_delete() on one page, and heap_get_latest_tid(), which follows
t_ctid links to a row's newest version.

Left out: WAL (tinypg logs no UPDATE or DELETE record, so pd_lsn is
left alone), updates that move to another page (with the free space map
and the visibility map), row locks and MultiXacts in t_xmax, combo
command IDs (a version deleted by the transaction that inserted it), TOAST,
and the checks for concurrent updaters that heap_update() makes before it
writes (row locks, a later lesson).
"""

import struct

from .heaptuple import SIZEOF_HEAP_TUPLE_HEADER, read_header, set_ctid
from .page import PD_ALL_VISIBLE, maxalign

HEAP_HASNULL = 0x0001
HEAP_HASVARWIDTH = 0x0002
HEAP_HASEXTERNAL = 0x0004
HEAP_HASOID_OLD = 0x0008
HEAP_XMAX_KEYSHR_LOCK = 0x0010
HEAP_COMBOCID = 0x0020
HEAP_XMAX_EXCL_LOCK = 0x0040
HEAP_XMAX_LOCK_ONLY = 0x0080
HEAP_XMIN_COMMITTED = 0x0100
HEAP_XMIN_INVALID = 0x0200
HEAP_XMAX_COMMITTED = 0x0400
HEAP_XMAX_INVALID = 0x0800
HEAP_XMAX_IS_MULTI = 0x1000
HEAP_UPDATED = 0x2000
HEAP_MOVED_OFF = 0x4000
HEAP_MOVED_IN = 0x8000
HEAP_KEYS_UPDATED = 0x2000          # in t_infomask2
HEAP_HOT_UPDATED = 0x4000
HEAP_ONLY_TUPLE = 0x8000

HEAP_LOCK_MASK = HEAP_XMAX_EXCL_LOCK | HEAP_XMAX_KEYSHR_LOCK
HEAP_MOVED = HEAP_MOVED_OFF | HEAP_MOVED_IN
HEAP_XMAX_BITS = (HEAP_XMAX_COMMITTED | HEAP_XMAX_INVALID | HEAP_XMAX_IS_MULTI
                  | HEAP_LOCK_MASK | HEAP_XMAX_LOCK_ONLY)
HEAP_XACT_MASK = 0xFFF0
HEAP2_XACT_MASK = 0xE000

INFOMASK_NAMES = [(HEAP_HASNULL, "HEAP_HASNULL"), (HEAP_HASVARWIDTH, "HEAP_HASVARWIDTH"),
                  (HEAP_HASEXTERNAL, "HEAP_HASEXTERNAL"), (HEAP_HASOID_OLD, "HEAP_HASOID_OLD"),
                  (HEAP_XMAX_KEYSHR_LOCK, "HEAP_XMAX_KEYSHR_LOCK"),
                  (HEAP_COMBOCID, "HEAP_COMBOCID"), (HEAP_XMAX_EXCL_LOCK, "HEAP_XMAX_EXCL_LOCK"),
                  (HEAP_XMAX_LOCK_ONLY, "HEAP_XMAX_LOCK_ONLY"),
                  (HEAP_XMIN_COMMITTED, "HEAP_XMIN_COMMITTED"),
                  (HEAP_XMIN_INVALID, "HEAP_XMIN_INVALID"),
                  (HEAP_XMAX_COMMITTED, "HEAP_XMAX_COMMITTED"),
                  (HEAP_XMAX_INVALID, "HEAP_XMAX_INVALID"),
                  (HEAP_XMAX_IS_MULTI, "HEAP_XMAX_IS_MULTI"), (HEAP_UPDATED, "HEAP_UPDATED"),
                  (HEAP_MOVED_OFF, "HEAP_MOVED_OFF"), (HEAP_MOVED_IN, "HEAP_MOVED_IN")]
INFOMASK2_NAMES = [(HEAP_KEYS_UPDATED, "HEAP_KEYS_UPDATED"),
                   (HEAP_HOT_UPDATED, "HEAP_HOT_UPDATED"), (HEAP_ONLY_TUPLE, "HEAP_ONLY_TUPLE")]


def flag_names(infomask, infomask2):
    """The bits set, by name, in the order pageinspect's
    heap_tuple_infomask_flags() lists them in raw_flags."""
    return ([n for bit, n in INFOMASK_NAMES if infomask & bit]
            + [n for bit, n in INFOMASK2_NAMES if infomask2 & bit])


def _header(page, offnum):
    lp = page.item_id(offnum)
    return lp.off, read_header(page.data[lp.off:lp.off + SIZEOF_HEAP_TUPLE_HEADER])


# offsets of the fields heap_update() and heap_delete() change
_FIELDS = {"xmin": (0, "<I"), "xmax": (4, "<I"), "cid": (8, "<I"), "infomask2": (18, "<H"),
           "infomask": (20, "<H")}


def _set(buf, off, **fields):
    """Write header fields of the tuple at off in buf."""
    for k, v in fields.items():
        struct.pack_into(_FIELDS[k][1], buf, off + _FIELDS[k][0], v)


def page_set_prunable(page, xid):
    """PageSetPrunable(): pd_prune_xid keeps the oldest xid that may have
    left something to prune."""
    prune = page.header().prune_xid
    if prune == 0 or ((xid - prune) & 0xFFFFFFFF) >= 0x80000000:
        page.set_header(prune_xid=xid)


def _clear_all_visible(page):
    """PageClearAllVisible(); the visibility map's bits are left out."""
    h = page.header()
    if h.flags & PD_ALL_VISIBLE:
        page.set_header(flags=h.flags & ~PD_ALL_VISIBLE)


def _mark_old(page, offnum, xid, cid, keys_updated, hot, ctid):
    """The old version's header, as heap_delete() and heap_update() leave
    it when its xmax was invalid (compute_new_xmax_infomask()'s first
    case): obsolete xmax bits cleared, HEAP_KEYS_UPDATED for a delete or a
    key change, the HOT flag, t_xmax, t_cid (cmax) and t_ctid."""
    off, h = _header(page, offnum)
    if not h["infomask"] & HEAP_XMAX_INVALID:
        raise NotImplementedError("a version with a live xmax (a lock or an update)")
    if h["xmin"] == xid:
        raise NotImplementedError("combo command IDs: the inserter changing its own row")
    infomask = h["infomask"] & ~(HEAP_XMAX_BITS | HEAP_MOVED)
    infomask2 = h["infomask2"] & ~(HEAP_KEYS_UPDATED | HEAP_HOT_UPDATED)
    if keys_updated:
        infomask2 |= HEAP_KEYS_UPDATED
    if hot:
        infomask2 |= HEAP_HOT_UPDATED
    _set(page.data, off, infomask=infomask, infomask2=infomask2, xmax=xid, cid=cid)
    set_ctid(memoryview(page.data)[off:], *ctid)


def heap_delete(page, blkno, offnum, xid, cid=0):
    """heap_delete(): t_xmax = xid, HEAP_KEYS_UPDATED (a delete takes the
    strongest row lock), not HOT-updated, t_ctid at the version itself."""
    page_set_prunable(page, xid)
    _clear_all_visible(page)
    _mark_old(page, offnum, xid, cid, True, False, (blkno, offnum))


def heap_update(page, blkno, offnum, newtup, xid, cid=0, indexed_changed=False,
                key_changed=False):
    """heap_update() when the new version fits on the old one's page.
    newtup: the new version as form_tuple() makes it. indexed_changed: a
    column some index uses changed value (no HOT then); key_changed: a
    column of a unique index (a "key") did, which takes the stronger lock
    and sets HEAP_KEYS_UPDATED. Returns the new version's offset number."""
    if page.heap_free_space() < maxalign(len(newtup)):
        raise NotImplementedError("the new version would go to another page")
    hot = not indexed_changed
    new = bytearray(newtup)
    h = read_header(new)
    # the new version: t_xmin, t_cmin, HEAP_UPDATED, no xmax, heap-only if HOT
    _set(new, 0, xmin=xid, cid=cid, xmax=0,
         infomask=h["infomask"] & ~HEAP_XACT_MASK | HEAP_UPDATED | HEAP_XMAX_INVALID,
         infomask2=h["infomask2"] & ~HEAP2_XACT_MASK | (HEAP_ONLY_TUPLE if hot else 0))
    page_set_prunable(page, xid)
    newoff = page.add_item(bytes(new))
    noff, _ = _header(page, newoff)
    set_ctid(memoryview(page.data)[noff:], blkno, newoff)       # RelationPutHeapTuple()
    _mark_old(page, offnum, xid, cid, key_changed, hot, (blkno, newoff))
    _clear_all_visible(page)
    return newoff


def latest_tid(page, blkno, offnum, visible):
    """heap_get_latest_tid() on one page: follow t_ctid from offnum while
    each link is valid, and return the last version visible(header) accepts.
    A link is followed only if the version has a real xmax (not invalid,
    not just a lock) and t_ctid points elsewhere; the next version must
    have the previous one's xmax as its xmin, else it is unrelated."""
    tid, prior_xmax, cur, path = (blkno, offnum), None, offnum, []
    while True:
        if not 1 <= cur <= page.max_offset() or page.item_id(cur).flags != 1:
            break
        _, h = _header(page, cur)
        if prior_xmax is not None and h["xmin"] != prior_xmax:
            break
        path.append(cur)
        if visible(h):
            tid = (blkno, cur)
        if (h["infomask"] & HEAP_XMAX_INVALID or h["infomask"] & HEAP_XMAX_LOCK_ONLY
                or h["ctid"] == (blkno, cur)):
            break
        cur, prior_xmax = h["ctid"][1], h["xmax"]
    return tid, path
