"""Freezing (lesson 16): what VACUUM writes into old tuples so that their
xids can be forgotten, and the limits that keep 32-bit xids from wrapping
around.

An xid is 32 bits, and xids are compared modulo 2^32: of two normal xids,
the older is the one the other is less than 2^31 ahead of
(TransactionIdPrecedes(), snapshot.xid_precedes()). Each xid therefore
has 2^31 - 1 xids in its past and as many in its future, and a tuple
whose xmin falls more than 2^31 behind the next xid would seem to come
from the future. Freezing prevents that: a frozen tuple's xmin is no
longer compared with anything. Freezing keeps the xmin and sets both
XMIN_COMMITTED and XMIN_INVALID in t_infomask (HEAP_XMIN_FROZEN,
htup_details.h).

VACUUM decides per page, inside heap_page_prune_and_freeze():
heap_prepare_freeze_tuple() makes each surviving tuple's freeze plan,
for an xmin or xmax older than OldestXmin; it also says whether the page
*must* be frozen, if some xid is older than FreezeLimit (by default
vacuum_freeze_min_age = 50 million xids before the next xid), or a
multixact older than MultiXactCutoff. heap_page_will_freeze() freezes a
page that must be frozen, and otherwise one that freezing would make
all-frozen when a full page image is being written anyway.

VACUUM also tracks the oldest xid it leaves behind in the table; that
becomes pg_class.relfrozenxid (and relminmxid for multixacts). The
oldest relfrozenxid of a database is its datfrozenxid, the oldest
datfrozenxid is the cluster's oldestXid, and SetTransactionIdLimit()
puts the cluster's limits at fixed distances from it.

Multixacts here are only what the recording needs: a lock-only multixact
older than OldestMxact, which freezing removes from xmax
(FreezeMultiXactId()'s first cases). One whose members include an
updater, or that is newer than OldestMxact, raises NotImplementedError.

Left out: xvac (old-style VACUUM FULL), the WAL record and its freeze
plans' deduplication, the multixact SLRUs, MultiXactMemberFreezeThreshold()
(effective_multixact_freeze_max_age is autovacuum_multixact_freeze_max_age
here), and eager scanning's freezing of all-visible pages.
"""

import struct
from typing import NamedTuple

from .page import LP_NORMAL, PD_ALL_VISIBLE
from .prune import DEAD, _header, prune_and_freeze
from .snapshot import INVALID_XID, xid_precedes
from .versions import (HEAP_HOT_UPDATED, HEAP_KEYS_UPDATED, HEAP_XMAX_BITS, HEAP_XMAX_INVALID,
                       HEAP_XMAX_IS_MULTI, HEAP_XMAX_LOCK_ONLY)
from .visibility import HEAP_XMIN_FROZEN

FIRST_NORMAL_XID = 3
FIRST_MULTI = 1
MAX_XID = 0xFFFFFFFF
INFOMASK2_AT, INFOMASK_AT, XMAX_AT = 18, 20, 4      # in the tuple header

VACUUM_FREEZE_MIN_AGE = 50_000_000
VACUUM_FREEZE_TABLE_AGE = 150_000_000
AUTOVACUUM_FREEZE_MAX_AGE = 200_000_000
VACUUM_MULTIXACT_FREEZE_MIN_AGE = 5_000_000
VACUUM_MULTIXACT_FREEZE_TABLE_AGE = 150_000_000
AUTOVACUUM_MULTIXACT_FREEZE_MAX_AGE = 400_000_000


def normal(xid):
    return xid >= FIRST_NORMAL_XID


def precedes_or_equals(a, b):
    return a == b or xid_precedes(a, b)


def mxid_precedes(a, b):
    """MultiXactIdPrecedes(): always modulo 2^32 (no special values below
    FirstMultiXactId but 0)."""
    return ((a - b) & MAX_XID) >= 0x80000000


def xid_age(xid, next_xid):
    """age(xid): how far xid is behind the next xid, as a signed 32-bit
    number; a normal xid more than 2^31 - 1 behind comes out negative."""
    if not normal(xid):
        return 2**31 - 1
    d = (next_xid - xid) & MAX_XID
    return d - 2**32 if d >= 2**31 else d


class Cutoffs(NamedTuple):
    relfrozenxid: int
    relminmxid: int
    oldest_xmin: int
    oldest_mxact: int
    freeze_limit: int
    multixact_cutoff: int


def vacuum_get_cutoffs(relfrozenxid, relminmxid, next_xid, oldest_xmin, next_mxid,
                       oldest_mxact, freeze=False):
    """vacuum_get_cutoffs(): the cutoffs and whether this VACUUM is
    aggressive. VACUUM (FREEZE) makes all four ages 0. Ages are subtracted
    modulo 2^32, as C's unsigned arithmetic does."""
    min_age = 0 if freeze else VACUUM_FREEZE_MIN_AGE
    table_age = 0 if freeze else VACUUM_FREEZE_TABLE_AGE
    mx_min_age = 0 if freeze else VACUUM_MULTIXACT_FREEZE_MIN_AGE
    mx_table_age = 0 if freeze else VACUUM_MULTIXACT_FREEZE_TABLE_AGE
    min_age = min(min_age, AUTOVACUUM_FREEZE_MAX_AGE // 2)
    freeze_limit = (next_xid - min_age) & MAX_XID
    if not normal(freeze_limit):
        freeze_limit = FIRST_NORMAL_XID
    if xid_precedes(oldest_xmin, freeze_limit):
        freeze_limit = oldest_xmin
    mx_min_age = min(mx_min_age, AUTOVACUUM_MULTIXACT_FREEZE_MAX_AGE // 2)
    mx_cutoff = (next_mxid - mx_min_age) & MAX_XID
    if mx_cutoff < FIRST_MULTI:
        mx_cutoff = FIRST_MULTI
    if mxid_precedes(oldest_mxact, mx_cutoff):
        mx_cutoff = oldest_mxact
    cutoffs = Cutoffs(relfrozenxid, relminmxid, oldest_xmin, oldest_mxact, freeze_limit,
                      mx_cutoff)
    table_age = min(table_age, int(AUTOVACUUM_FREEZE_MAX_AGE * 0.95))
    aggressive_xid = (next_xid - table_age) & MAX_XID
    if not normal(aggressive_xid):
        aggressive_xid = FIRST_NORMAL_XID
    if precedes_or_equals(relfrozenxid, aggressive_xid):
        return cutoffs, True
    mx_table_age = min(mx_table_age, int(AUTOVACUUM_MULTIXACT_FREEZE_MAX_AGE * 0.95))
    aggressive_mxid = (next_mxid - mx_table_age) & MAX_XID
    if aggressive_mxid < FIRST_MULTI:
        aggressive_mxid = FIRST_MULTI
    return cutoffs, relminmxid == aggressive_mxid or mxid_precedes(relminmxid, aggressive_mxid)


class PageFreeze:
    """HeapPageFreeze: what heap_prepare_freeze_tuple() learns about a
    page. The two pairs of trackers are the oldest xid and multixact the
    page will still hold if it is frozen, and if it isn't."""

    def __init__(self, new_relfrozenxid, new_relminmxid):
        self.freeze_required = False
        self.freeze_relfrozenxid = self.nofreeze_relfrozenxid = new_relfrozenxid
        self.freeze_relminmxid = self.nofreeze_relminmxid = new_relminmxid
        self.conflict_xid = INVALID_XID


class FreezePlan(NamedTuple):
    """HeapTupleFreeze: what the tuple's header becomes."""
    offset: int
    xmax: int
    infomask: int
    infomask2: int


def freeze_multixact(multi, infomask, cutoffs, pagefrz, multis):
    """FreezeMultiXactId(), its first cases: returns the new xmax, or None
    to leave the multixact alone. multis maps a multixact to its members
    [(xid, mode)] and whether it only locks."""
    if mxid_precedes(multi, cutoffs.relminmxid):
        raise ValueError(f"found multixact {multi} from before relminmxid {cutoffs.relminmxid}")
    if mxid_precedes(multi, cutoffs.oldest_mxact):
        if infomask & HEAP_XMAX_LOCK_ONLY:
            pagefrz.freeze_required = True
            return INVALID_XID                      # FRM_INVALIDATE_XMAX
        raise NotImplementedError("an old multixact with an updater")
    raise NotImplementedError("a multixact newer than OldestMxact")


def should_freeze(t, cutoffs, pagefrz, multis):
    """heap_tuple_should_freeze(): does an xid of this tuple older than
    FreezeLimit (a multixact older than MultiXactCutoff, or a member xid
    older than FreezeLimit) force the page to be frozen? Moves the
    no-freeze trackers back to its oldest xid and multixact."""
    freeze = False
    # HeapTupleHeaderGetXmin(): FrozenTransactionId once the xmin is frozen
    frozen = t["infomask"] & HEAP_XMIN_FROZEN == HEAP_XMIN_FROZEN
    xids = [] if frozen else [t["xmin"]]
    if t["infomask"] & HEAP_XMAX_IS_MULTI:
        multi = t["xmax"]
        if mxid_precedes(multi, pagefrz.nofreeze_relminmxid):
            pagefrz.nofreeze_relminmxid = multi
        freeze |= mxid_precedes(multi, cutoffs.multixact_cutoff)
        xids += [x for x, _ in multis[str(multi)]["members"]]
    else:
        xids.append(t["xmax"])
    for xid in xids:
        if normal(xid):
            if xid_precedes(xid, pagefrz.nofreeze_relfrozenxid):
                pagefrz.nofreeze_relfrozenxid = xid
            freeze |= xid_precedes(xid, cutoffs.freeze_limit)
    return freeze


def prepare_freeze_tuple(off, t, cutoffs, pagefrz, multis):
    """heap_prepare_freeze_tuple(): the tuple's freeze plan, or None if
    freezing would change nothing about it; and whether it is, or will be
    once the plan is carried out, totally frozen."""
    xmin_frozen = xmax_frozen = False
    freeze_xmin = freeze_xmax = replace_xmax = False
    xmax, infomask, infomask2 = t["xmax"], t["infomask"], t["infomask2"]
    xid = t["xmin"]
    if not normal(xid) or t["infomask"] & HEAP_XMIN_FROZEN == HEAP_XMIN_FROZEN:
        xmin_frozen = True
    else:
        if xid_precedes(xid, cutoffs.relfrozenxid):
            raise ValueError(f"found xmin {xid} from before relfrozenxid {cutoffs.relfrozenxid}")
        freeze_xmin = xid_precedes(xid, cutoffs.oldest_xmin)
        if freeze_xmin and xid_precedes(pagefrz.conflict_xid, xid):
            pagefrz.conflict_xid = xid
    xid = t["xmax"]
    if t["infomask"] & HEAP_XMAX_IS_MULTI:
        new = freeze_multixact(xid, t["infomask"], cutoffs, pagefrz, multis)
        if new == INVALID_XID:
            freeze_xmax = True
    elif normal(xid):
        if xid_precedes(xid, cutoffs.relfrozenxid):
            raise ValueError(f"found xmax {xid} from before relfrozenxid {cutoffs.relfrozenxid}")
        freeze_xmax = xid_precedes(xid, cutoffs.oldest_xmin)
    elif xid == INVALID_XID:
        xmax_frozen = True
    if freeze_xmin:
        infomask |= HEAP_XMIN_FROZEN
    if freeze_xmax:
        xmax = INVALID_XID
        infomask = infomask & ~HEAP_XMAX_BITS | HEAP_XMAX_INVALID
        infomask2 &= ~(HEAP_HOT_UPDATED | HEAP_KEYS_UPDATED)
    totally = (freeze_xmin or xmin_frozen) and (freeze_xmax or xmax_frozen)
    if not pagefrz.freeze_required and not (xmin_frozen and xmax_frozen):
        pagefrz.freeze_required = should_freeze(t, cutoffs, pagefrz, multis)
    plan = FreezePlan(off, xmax, infomask, infomask2) \
        if freeze_xmin or freeze_xmax or replace_xmax else None
    return plan, totally


def page_will_freeze(pagefrz, nfrozen, set_all_frozen, did_tuple_hint_fpi, do_prune,
                     do_hint_prune, needs_backup):
    """heap_page_will_freeze(): freeze when an xid older than FreezeLimit
    requires it; otherwise only if it makes the page all-frozen and a full
    page image is written anyway: one the hint bits set while checking
    the tuples already caused, or one the prune record will carry
    (needs_backup: the page hasn't been logged since the last checkpoint
    began). Checksums are on, so hint bits are WAL-logged."""
    if pagefrz.freeze_required:
        return True
    if set_all_frozen and nfrozen > 0:
        if did_tuple_hint_fpi:
            return True
        if (do_prune or do_hint_prune) and needs_backup:
            return True
    return False


def execute_freeze(page, plans):
    """heap_execute_freeze_tuple() for each plan: the new xmax, t_infomask
    and t_infomask2, written into the tuple header on the page."""
    for p in plans:
        at = page.item_id(p.offset).off
        struct.pack_into("<I", page.data, at + XMAX_AT, p.xmax)
        struct.pack_into("<H", page.data, at + INFOMASK2_AT, p.infomask2)
        struct.pack_into("<H", page.data, at + INFOMASK_AT, p.infomask)


class FreezeResult:
    def __init__(self):
        self.plan = None
        self.plans = []
        self.do_freeze = False
        self.did_tuple_hint_fpi = False
        self.set_all_frozen = False
        self.pagefrz = None


def lazy_scan_prune(page, reader, vis, cutoffs, trackers, multis, redo_lsn):
    """VACUUM's first pass on one page, heap_page_prune_and_freeze() with
    freezing: prune (lesson 14), then plan each surviving tuple's freezing
    and decide for the page. trackers is [NewRelfrozenXid, NewRelminMxid],
    moved back to what the page keeps. redo_lsn is the last checkpoint's
    redo LSN: the hint bits that checking the tuples sets cost a full page
    image if the page's LSN is not after it."""
    r = FreezeResult()
    lsn = page.header().lsn
    needs_backup = lsn <= redo_lsn
    masks = {off: _header(page, off)["infomask"] for off in range(1, page.max_offset() + 1)
             if page.item_id(off).flags == LP_NORMAL}
    r.plan = plan = prune_and_freeze(page, reader, vis, None, set_vm=True,
                                     oldest_xmin=cutoffs.oldest_xmin)
    hinted = any(_header(page, off)["infomask"] != m for off, m in masks.items()
                 if page.item_id(off).flags == LP_NORMAL and off not in plan.unused)
    r.did_tuple_hint_fpi = hinted and needs_backup
    r.pagefrz = pagefrz = PageFreeze(*trackers)
    set_all_frozen = plan.set_all_visible
    for off in range(1, page.max_offset() + 1):
        if page.item_id(off).flags != LP_NORMAL or plan.htsv.get(off) == DEAD:
            continue
        p, totally = prepare_freeze_tuple(off, _header(page, off), cutoffs, pagefrz, multis)
        if p:
            r.plans.append(p)
        set_all_frozen &= totally
    r.do_freeze = page_will_freeze(pagefrz, len(r.plans), set_all_frozen, r.did_tuple_hint_fpi,
                                   plan.do_prune, plan.do_hint_prune, needs_backup)
    if r.do_freeze:
        execute_freeze(page, r.plans)
        trackers[:] = [pagefrz.freeze_relfrozenxid, pagefrz.freeze_relminmxid]
    else:
        r.plans = []
        set_all_frozen = False
        trackers[:] = [pagefrz.nofreeze_relfrozenxid, pagefrz.nofreeze_relminmxid]
    r.set_all_frozen = set_all_frozen and bool(page.header().flags & PD_ALL_VISIBLE)
    return r


def new_relfrozenxid(old, new, next_xid):
    """vac_update_relstats(): relfrozenxid moves only forward (or back
    from a value in the future). Returns the value kept and whether it
    changed."""
    if normal(new) and old != new and (xid_precedes(old, new) or xid_precedes(next_xid, old)):
        return new, True
    return old, False


def new_relminmxid(old, new, next_mxid):
    if new != 0 and old != new and (mxid_precedes(old, new) or mxid_precedes(next_mxid, old)):
        return new, True
    return old, False


class Limits(NamedTuple):
    vac: int
    warn: int
    stop: int
    wrap: int


def set_transaction_id_limit(oldest_xid, autovacuum_freeze_max_age=AUTOVACUUM_FREEZE_MAX_AGE):
    """SetTransactionIdLimit(): from the oldest xid that may still be
    unfrozen anywhere, where xid assignment wraps (2^31 - 1 later), stops
    (3 million before that), warns (100 million before), and where
    autovacuum is forced to start freezing (autovacuum_freeze_max_age
    later). All modulo 2^32, stepping over the special xids 0 to 2."""
    wrap = (oldest_xid + (MAX_XID >> 1)) & MAX_XID
    if wrap < FIRST_NORMAL_XID:
        wrap += FIRST_NORMAL_XID
    stop = (wrap - 3_000_000) & MAX_XID
    if stop < FIRST_NORMAL_XID:
        stop = (stop - FIRST_NORMAL_XID) & MAX_XID
    warn = (wrap - 100_000_000) & MAX_XID
    if warn < FIRST_NORMAL_XID:
        warn = (warn - FIRST_NORMAL_XID) & MAX_XID
    vac = (oldest_xid + autovacuum_freeze_max_age) & MAX_XID
    if vac < FIRST_NORMAL_XID:
        vac += FIRST_NORMAL_XID
    return Limits(vac, warn, stop, wrap)


def visible_after(xmin, infomask, next_xid):
    """Whether a snapshot taken with no transaction running sees a tuple
    with this committed xmin (HeapTupleSatisfiesMVCC() with
    XidInMVCCSnapshot()): a frozen xmin always; another one only if it
    precedes the snapshot's xmax, the next xid."""
    if infomask & HEAP_XMIN_FROZEN == HEAP_XMIN_FROZEN:
        return True
    return xid_precedes(xmin, next_xid)


__all__ = ["xid_age", "Cutoffs", "vacuum_get_cutoffs", "PageFreeze", "FreezePlan",
           "freeze_multixact", "should_freeze", "prepare_freeze_tuple", "page_will_freeze",
           "execute_freeze", "lazy_scan_prune", "new_relfrozenxid", "new_relminmxid",
           "Limits", "set_transaction_id_limit", "visible_after"]
