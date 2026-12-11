"""HOT chains and pruning on read (lesson 13).

An UPDATE that changes no indexed column and fits on the same page is HOT
(lesson 10): the new version is a heap-only tuple, and the indexes keep
pointing at the chain's first line pointer, its root. A read that reaches
the root follows t_ctid along the chain (heap_hot_search_buffer()).

Versions nobody can see any more are removed by the next read of the page
that finds it worth doing: heap_page_prune_opt(), called before a scan or
an index fetch looks at a page. It returns at once unless pd_prune_xid
says something may be removable, that xid is older than every snapshot
that may still need it (the backend's GlobalVis bounds), and the page is
short of space (less than 10% free, or marked full). Then
heap_page_prune_and_freeze() classifies every tuple
(HeapTupleSatisfiesVacuumHorizon(), which sets hint bits as it goes),
walks each HOT chain from its root, and plans: a root whose whole chain
is dead becomes LP_DEAD (its index entries still point at it), a root
with live versions later in its chain becomes a redirect to the first of
them, and dead heap-only tuples become LP_UNUSED, free for the next
insert. PageRepairFragmentation() then moves the remaining tuples
together at the end of the page.

The horizon is a backend's own: GlobalVisTestIsRemovableXid() decides
from two bounds kept per backend, and recomputes the exact one from the
proc array only when the backend's newest snapshot has a different xmin
than when it last did.

Here: the per-backend bounds, as a ProcArray (lesson 11) that keeps them;
HeapTupleSatisfiesVacuumHorizon(); heap_page_prune_opt() and the prune
planner, executor and PageRepairFragmentation(), byte for byte;
heap_hot_search_buffer().

VACUUM (lesson 14) calls the same planner with two more things: the
OldestXmin it computed when it started, so that a deleter older than that
is always DEAD, and, for a table without indexes, permission to mark dead
line pointers unused at once. The plan then also counts what VACUUM
reports (tuples removed, live, dead but not yet removable) and lists the
LP_DEAD line pointers left on the page, old and new, whose index entries
VACUUM must delete.

Left out: freezing (VACUUM's part of heap_page_prune_and_freeze()), the
visibility map itself (setting a page all-visible here only sets
PD_ALL_VISIBLE and clears pd_prune_xid; the map's bit, the fast path for
pages the map marks, and the rule that skips it when that would log a
full-page image are not modelled), the WAL record (the plan is what it
carries), the cleanup lock (a read that can't get it doesn't prune),
MultiXact xmax, replication slots, recovery, and catalog, shared and
temporary tables' horizons. Xids are compared as plain numbers, as
PostgreSQL's 64-bit FullTransactionIds are; tinypg never wraps around.
"""

import struct
from typing import NamedTuple

from .clog import COMMITTED
from .heaptuple import SIZEOF_HEAP_TUPLE_HEADER, read_header
from .page import (BLCKSZ, ITEM_ID, LP_DEAD, LP_NORMAL, LP_REDIRECT, LP_UNUSED,
                   PD_ALL_VISIBLE, PD_HAS_FREE_LINES, PD_PAGE_FULL, SIZE_OF_ITEM_ID,
                   SIZE_OF_PAGE_HEADER, maxalign, pack_item_id)
from .snapshot import INVALID_XID, ProcArray, xid_precedes
from .versions import (HEAP_HOT_UPDATED, HEAP_ONLY_TUPLE, HEAP_XMAX_COMMITTED,
                       HEAP_XMAX_INVALID, HEAP_XMIN_COMMITTED, HEAP_XMIN_INVALID)
from .visibility import INFOMASK_AT, Hints, xmax_is_locked_only, xmin_committed, xmin_invalid

DEAD, LIVE, RECENTLY_DEAD, INSERT_IN_PROGRESS, DELETE_IN_PROGRESS = (
    "DEAD", "LIVE", "RECENTLY_DEAD", "INSERT_IN_PROGRESS", "DELETE_IN_PROGRESS")
HEAP_DEFAULT_FILLFACTOR = 100


# -- the horizon: GlobalVisDataRels, one per backend --

class GlobalVis:
    """A backend's bounds for ordinary tables. An xid older than
    maybe_needed is removable for sure; one at or past definitely_needed is
    surely still needed; between them, the backend may recompute. last_xmin
    is ComputeXidHorizonsResultLastXmin, recent_xmin is RecentXmin (its
    newest snapshot's xmin)."""

    def __init__(self):
        self.maybe_needed = INVALID_XID
        self.definitely_needed = INVALID_XID
        self.last_xmin = INVALID_XID
        self.recent_xmin = INVALID_XID


class Horizons(ProcArray):
    """Lesson 11's proc array, plus what GetSnapshotData() and
    GlobalVisUpdate() keep for each backend. oldest_xid is
    TransamVariables->oldestXid, the cluster's oldest unfrozen xid."""

    def __init__(self, latest_completed, oldest_xid):
        super().__init__(latest_completed)
        self.oldest_xid = oldest_xid
        self.vis = {}

    def vis_of(self, proc):
        return self.vis.setdefault(proc.name, GlobalVis())

    def get_snapshot_data(self, me, curcid=0):
        """GetSnapshotData(), then its "maintain state for GlobalVis*" part:
        definitely_needed moves up to the snapshot's xmin, maybe_needed at
        least to oldestXid."""
        snap = super().get_snapshot_data(me, curcid)
        v = self.vis_of(me)
        v.recent_xmin = snap.xmin
        v.definitely_needed = max(snap.xmin, v.definitely_needed)
        v.maybe_needed = max(v.maybe_needed, self.oldest_xid)
        return snap

    def oldest_nonremovable(self):
        """ComputeXidHorizons()'s data_oldest_nonremovable: the oldest xid or
        xmin any backend advertises, or latestCompletedXid + 1."""
        oldest = self.latest_completed + 1
        for proc in self.procs:
            xmin = min((x for x in (proc.xmin, proc.xid) if x != INVALID_XID), default=None)
            if xmin is not None:
                oldest = min(oldest, xmin)
        return oldest

    def update(self, me):
        """GlobalVisUpdate() and GlobalVisUpdateApply()."""
        v = self.vis_of(me)
        v.maybe_needed = self.oldest_nonremovable()
        v.definitely_needed = max(v.maybe_needed, v.definitely_needed)
        v.last_xmin = v.recent_xmin

    def is_removable(self, me, xid, allow_update=True):
        """GlobalVisTestIsRemovableXid(): whether no snapshot can still
        need what xid changed. Returns (answer, whether it recomputed)."""
        v = self.vis_of(me)
        if xid < v.maybe_needed:
            return True, False
        if xid >= v.definitely_needed:
            return False, False
        if allow_update and self.should_update(me):
            self.update(me)
            return xid < v.maybe_needed, True
        return False, False

    def should_update(self, me):
        """GlobalVisTestShouldUpdate(): never computed yet, or the bounds
        differ and the newest snapshot's xmin changed since the last time."""
        v = self.vis_of(me)
        if v.last_xmin == INVALID_XID:
            return True
        if v.maybe_needed >= v.definitely_needed:
            return False
        return v.recent_xmin != v.last_xmin

    def in_progress(self, xid):
        """TransactionIdIsInProgress(), from the proc array."""
        return any(p.xid == xid or xid in p.subxids for p in self.procs)


# -- one tuple: HeapTupleSatisfiesVacuumHorizon() --

def _set_hint(page, lp, bit, xid, hints):
    hints.set = 0
    hints.want(bit, xid)
    if hints.set:
        mask = struct.unpack_from("<H", page.data, lp.off + INFOMASK_AT)[0]
        struct.pack_into("<H", page.data, lp.off + INFOMASK_AT, mask | hints.set)


def satisfies_vacuum(page, off, reader, procs, hints):
    """HeapTupleSatisfiesVacuumHorizon(): what any transaction could still
    see of the tuple at off, setting hint bits into the page as it learns
    outcomes. Returns (result, dead_after): RECENTLY_DEAD comes with the
    deleter's xid, for the caller to test against its horizon."""
    lp = page.item_id(off)

    def h():
        return read_header(page.data[lp.off:lp.off + SIZEOF_HEAP_TUPLE_HEADER])

    t = h()
    mask = t["infomask"]
    if not xmin_committed(mask):
        if xmin_invalid(mask):
            return DEAD, None
        if reader.is_current(t["xmin"]):
            if mask & HEAP_XMAX_INVALID or xmax_is_locked_only(mask):
                return INSERT_IN_PROGRESS, None
            if reader.is_current(t["xmax"]):
                return DELETE_IN_PROGRESS, None
            _set_hint(page, lp, HEAP_XMAX_INVALID, 0, hints)
            return INSERT_IN_PROGRESS, None
        if procs.in_progress(t["xmin"]):
            return INSERT_IN_PROGRESS, None
        if reader.did_commit(t["xmin"]):
            _set_hint(page, lp, HEAP_XMIN_COMMITTED, t["xmin"], hints)
        else:
            _set_hint(page, lp, HEAP_XMIN_INVALID, 0, hints)
            return DEAD, None
    if mask & HEAP_XMAX_INVALID:
        return LIVE, None
    if xmax_is_locked_only(mask):
        if not mask & HEAP_XMAX_COMMITTED and not procs.in_progress(t["xmax"]):
            _set_hint(page, lp, HEAP_XMAX_INVALID, 0, hints)
        return LIVE, None
    if not mask & HEAP_XMAX_COMMITTED:
        if procs.in_progress(t["xmax"]):
            return DELETE_IN_PROGRESS, None
        if reader.did_commit(t["xmax"]):
            _set_hint(page, lp, HEAP_XMAX_COMMITTED, t["xmax"], hints)
        else:
            _set_hint(page, lp, HEAP_XMAX_INVALID, 0, hints)
            return LIVE, None
    return RECENTLY_DEAD, t["xmax"]


def is_hot_updated(t):
    """HeapTupleHeaderIsHotUpdated(): the flag, a valid xmax, a valid xmin."""
    return (bool(t["infomask2"] & HEAP_HOT_UPDATED) and not t["infomask"] & HEAP_XMAX_INVALID
            and not xmin_invalid(t["infomask"]))


def is_heap_only(t):
    return bool(t["infomask2"] & HEAP_ONLY_TUPLE)


# -- the plan: prune_freeze_plan() and heap_prune_chain() --

class Plan:
    """What heap_page_prune_and_freeze() decided: the line pointers to
    redirect (root -> first live member), to mark LP_DEAD, to mark
    LP_UNUSED, in the order they were recorded (the WAL record's order);
    the page's next pd_prune_xid; the newest xid whose effects it removes
    (snapshotConflictHorizon, for standbys); and each tuple's verdict."""

    def __init__(self, mark_unused_now=False):
        self.redirected, self.dead, self.unused = [], [], []
        self.mark_unused_now = mark_unused_now
        self.deadoffsets = []           # LP_DEAD after the prune, for VACUUM
        self.ndeleted = self.live_tuples = self.recently_dead_tuples = 0
        self.hastup = False
        self.htsv = {}
        self.processed = set()
        self.new_prune_xid = INVALID_XID
        self.latest_xid_removed = INVALID_XID
        self.lpdead_items = 0
        self.set_all_visible = False
        self.newest_live_xid = INVALID_XID
        self.conflict_xid = INVALID_XID
        self.do_prune = self.do_hint_prune = self.do_set_vm = False

    # the heap_prune_record_*() functions; was_normal: the line pointer
    # held a tuple, which counts as deleted (not a redirect changing)
    def redirect(self, off, to, was_normal=True):
        self.processed.add(off)
        self.redirected.append((off, to))
        self.ndeleted += was_normal
        self.hastup = True

    def mark_dead(self, off, was_normal=True):
        """heap_prune_record_dead_or_unused(): LP_DEAD, or LP_UNUSED at once
        when VACUUM says no index can point at it."""
        if self.mark_unused_now:
            self.mark_unused(off, was_normal)
            return
        self.processed.add(off)
        self.dead.append(off)
        self.deadoffsets.append(off)
        self.lpdead_items += 1
        self.ndeleted += was_normal

    def mark_unused(self, off, was_normal=True):
        self.processed.add(off)
        self.unused.append(off)
        self.ndeleted += was_normal

    def unchanged_dead(self, off):
        """heap_prune_record_unchanged_lp_dead(): an LP_DEAD line pointer an
        earlier prune left, still waiting for VACUUM."""
        self.processed.add(off)
        self.deadoffsets.append(off)
        self.lpdead_items += 1

    def prunable(self, xid):
        if self.new_prune_xid == INVALID_XID or xid < self.new_prune_xid:
            self.new_prune_xid = xid

    def unchanged_normal(self, page, off):
        self.processed.add(off)
        self.hastup = True
        t = _header(page, off)
        verdict = self.htsv[off]
        if verdict in (LIVE, DELETE_IN_PROGRESS):
            self.live_tuples += 1
        elif verdict == RECENTLY_DEAD:
            self.recently_dead_tuples += 1
        if verdict == LIVE:
            if not xmin_committed(t["infomask"]):
                self.set_all_visible = False
            elif t["xmin"] > self.newest_live_xid:
                self.newest_live_xid = t["xmin"]
        elif verdict in (RECENTLY_DEAD, DELETE_IN_PROGRESS):
            self.set_all_visible = False
            self.prunable(t["xmax"])
        elif verdict == INSERT_IN_PROGRESS:
            self.set_all_visible = False
            self.prunable(t["xmin"])

    def advance_conflict_horizon(self, t, status):
        """HeapTupleHeaderAdvanceConflictHorizon(): a removed tuple whose
        inserter committed was deleted by its xmax, which may still be
        running on a standby's snapshot."""
        mask = t["infomask"]
        if xmin_committed(mask) or (not xmin_invalid(mask) and status(t["xmin"]) == COMMITTED):
            if t["xmax"] != t["xmin"] and t["xmax"] > self.latest_xid_removed:
                self.latest_xid_removed = t["xmax"]


def _header(page, off):
    lp = page.item_id(off)
    return read_header(page.data[lp.off:lp.off + SIZEOF_HEAP_TUPLE_HEADER])


def plan_prune(page, reader, procs, me, set_vm=False, oldest_xmin=None,
               mark_unused_now=False):
    """prune_freeze_plan(): every tuple classified, from the last line
    pointer down; then each chain walked from its root, roots in
    ascending order; then the heap-only tuples no chain reached. A
    RECENTLY_DEAD tuple counts as DEAD if its deleter is older than
    VACUUM's oldest_xmin, when there is one, or than the backend's horizon
    (heap_prune_satisfies_vacuum())."""
    plan = Plan(mark_unused_now)
    plan.set_all_visible = set_vm
    hints = Hints(reader, page.header().lsn)
    maxoff = page.max_offset()
    roots, heap_only = [], []
    for off in range(maxoff, 0, -1):
        lp = page.item_id(off)
        if lp.flags == LP_UNUSED:
            plan.processed.add(off)
            continue
        if lp.flags == LP_DEAD:
            if mark_unused_now:
                plan.mark_unused(off, was_normal=False)
            else:
                plan.unchanged_dead(off)
            continue
        if lp.flags == LP_REDIRECT:
            roots.append(off)
            continue
        verdict, dead_after = satisfies_vacuum(page, off, reader, procs, hints)
        if verdict == RECENTLY_DEAD and (
                oldest_xmin is not None and xid_precedes(dead_after, oldest_xmin)
                or procs.is_removable(me, dead_after)[0]):
            verdict = DEAD
        plan.htsv[off] = verdict
        (heap_only if is_heap_only(_header(page, off)) else roots).append(off)
    for off in reversed(roots):
        if off not in plan.processed:
            prune_chain(page, maxoff, off, plan, reader.status)
    for off in reversed(heap_only):
        if off in plan.processed:
            continue
        if plan.htsv[off] == DEAD:
            t = _header(page, off)
            if is_hot_updated(t):
                raise ValueError(f"dead heap-only tuple {off} is not linked to from any HOT chain")
            plan.advance_conflict_horizon(t, reader.status)
            plan.mark_unused(off)
        else:
            plan.unchanged_normal(page, off)
    return plan


def prune_chain(page, maxoff, root, plan, status):
    """heap_prune_chain(): follow the chain from root while each member's
    xmin is the previous one's xmax. The part removed is the first
    ndeadchain members, up to the last DEAD one: the walk goes on past
    RECENTLY_DEAD members in case a DEAD one follows, and takes them with
    it (pruneheap.c: a DEAD tuple left with storage would confuse
    VACUUM)."""
    rootlp = page.item_id(root)
    chain, ndeadchain, prior_xmax, off = [], 0, None, root
    ended = False                       # left the loop by "goto process_chain"
    while 1 <= off <= maxoff and off not in plan.processed:
        lp = page.item_id(off)
        if lp.flags == LP_REDIRECT:
            if chain:
                break                   # a redirect only starts a chain
            chain.append(off)
            off = lp.off
            continue
        t = _header(page, off)
        if prior_xmax is not None and t["xmin"] != prior_xmax:
            break
        chain.append(off)
        verdict = plan.htsv[off]
        if verdict == DEAD:
            ndeadchain = len(chain)
            plan.advance_conflict_horizon(t, status)
        elif verdict != RECENTLY_DEAD:
            ended = True
            break
        if not is_hot_updated(t):
            ended = True
            break
        off, prior_xmax = t["ctid"][1], t["xmax"]
    if not ended and rootlp.flags == LP_REDIRECT and len(chain) < 2:
        plan.mark_dead(root, was_normal=False)      # a redirect to nothing
        return
    if ndeadchain == 0:
        start = 0
        if rootlp.flags == LP_REDIRECT:
            plan.processed.add(root)
            start = 1
        for off in chain[start:]:
            plan.unchanged_normal(page, off)
    elif ndeadchain == len(chain):
        plan.mark_dead(root, was_normal=rootlp.flags == LP_NORMAL)
        for off in chain[1:]:
            plan.mark_unused(off)
    else:
        plan.redirect(root, chain[ndeadchain], was_normal=rootlp.flags == LP_NORMAL)
        for off in chain[1:ndeadchain]:
            plan.mark_unused(off)
        for off in chain[ndeadchain:]:
            plan.unchanged_normal(page, off)


# -- carrying it out: heap_page_prune_execute() and PageRepairFragmentation() --

def _set_item_id(page, off, lp_off, flags, length):
    ITEM_ID.pack_into(page.data, SIZE_OF_PAGE_HEADER + (off - 1) * SIZE_OF_ITEM_ID,
                      pack_item_id(lp_off, flags, length))


def execute(page, plan):
    """heap_page_prune_execute(): rewrite the line pointers, then compact."""
    for off, to in plan.redirected:
        _set_item_id(page, off, to, LP_REDIRECT, 0)        # ItemIdSetRedirect()
    for off in plan.dead:
        _set_item_id(page, off, 0, LP_DEAD, 0)              # ItemIdSetDead()
    for off in plan.unused:
        _set_item_id(page, off, 0, LP_UNUSED, 0)            # ItemIdSetUnused()
    repair_fragmentation(page)


def repair_fragmentation(page):
    """PageRepairFragmentation(): the tuples still pointed at move up
    against the end of the page, in line pointer order, and the space they
    leave is left as it was, not zeroed. Unused line pointers at the end of
    the array go away (pd_lower moves down); PD_HAS_FREE_LINES says
    whether any unused one is left."""
    h = page.header()
    items, nunused, final_used, presorted, last = [], 0, 0, True, h.special
    for off in range(1, page.max_offset() + 1):
        lp = page.item_id(off)
        if lp.flags == LP_UNUSED:
            _set_item_id(page, off, 0, LP_UNUSED, 0)
            nunused += 1
            continue
        if lp.len > 0:                                      # ItemIdHasStorage()
            if last > lp.off:
                last = lp.off
            else:
                presorted = False
            items.append((off, lp.off, maxalign(lp.len)))
        final_used = off
    if items:
        compactify_tuples(page, items, presorted)
    else:
        page.set_header(upper=h.special)
    nline = page.max_offset()
    if final_used != nline:
        nunused -= nline - final_used
        page.set_header(lower=page.header().lower - SIZE_OF_ITEM_ID * (nline - final_used))
    flags = page.header().flags
    page.set_header(flags=flags | PD_HAS_FREE_LINES if nunused else flags & ~PD_HAS_FREE_LINES)


def compactify_tuples(page, items, presorted):
    """compactify_tuples(): items is [(offnum, offset, aligned length)] in
    line pointer order. The tuples already packed against the end stay put;
    the rest are copied, a run of adjacent ones at a time, downwards from
    there. When they were in descending order of offset (presorted) the
    copies can overlap and are memmove()s within the page; otherwise they
    come from a copy of the page (scratch), of only the tuples when there
    are few of them, else of everything from pd_upper down to the packed
    end."""
    h = page.header()
    data = page.data
    upper, i = h.special, 0
    if not presorted and len(items) < page.max_offset() // 4:
        src = bytearray(BLCKSZ)
        for _, off, length in items:
            src[off:off + length] = data[off:off + length]
    else:
        while i < len(items) and upper == items[i][1] + items[i][2]:
            upper -= items[i][2]
            i += 1
        if presorted:
            src = data
        else:
            src = bytearray(BLCKSZ)
            src[h.upper:upper] = data[h.upper:upper]
    if i == len(items):
        page.set_header(upper=upper)
        return
    copy_tail = copy_head = items[i][1] + items[i][2]
    for off_number, off, length in items[i:]:
        if copy_head != off + length:
            data[upper:upper + copy_tail - copy_head] = bytes(src[copy_head:copy_tail])
            copy_tail = off + length
        upper -= length
        copy_head = off
        lp = page.item_id(off_number)
        _set_item_id(page, off_number, upper, lp.flags, lp.len)
    data[upper:upper + copy_tail - copy_head] = bytes(src[copy_head:copy_tail])
    page.set_header(upper=upper)


# -- the whole of it, as a read calls it --

class Decision(NamedTuple):
    """What heap_page_prune_opt() did: why it stopped (None if it pruned),
    the prune_xid it tested, the horizon it tested against, whether it
    recomputed that, the free space it saw, and the plan if it got that
    far."""
    why: object
    prune_xid: int
    horizon: int
    recomputed: bool
    free: int
    plan: object


def prune_opt(page, reader, procs, me, read_only=False, fillfactor=HEAP_DEFAULT_FILLFACTOR):
    """heap_page_prune_opt() on one page, as the backend whose proc is me:
    prune if pd_prune_xid is older than its horizon and the page is short
    of space: marked full, or with less room than the table's fillfactor
    leaves free, and never less than 10%. read_only: the statement only
    reads the table (a SELECT), which may then mark the page all-visible
    as well."""
    h = page.header()
    prune_xid, v = h.prune_xid, procs.vis_of(me)
    free = page.heap_free_space()
    if prune_xid == INVALID_XID:
        return Decision("no prune_xid", prune_xid, v.maybe_needed, False, free, None)
    removable, recomputed = procs.is_removable(me, prune_xid)
    if not removable:
        return Decision("prune_xid not removable", prune_xid, v.maybe_needed, recomputed,
                        free, None)
    minfree = max(BLCKSZ * (100 - fillfactor) // 100, BLCKSZ // 10)
    if not (h.flags & PD_PAGE_FULL or free < minfree):
        return Decision(f"free space {free} >= {minfree}", prune_xid, v.maybe_needed,
                        recomputed, free, None)
    plan = prune_and_freeze(page, reader, procs, me, read_only)
    return Decision(None, prune_xid, v.maybe_needed, recomputed, free, plan)


def prune_and_freeze(page, reader, procs, me, set_vm=False, oldest_xmin=None,
                     mark_unused_now=False):
    """heap_page_prune_and_freeze() without freezing: plan, then change
    the page in its order: pd_prune_xid, the line pointers and the
    compaction, PD_ALL_VISIBLE. oldest_xmin and mark_unused_now are
    VACUUM's (plan_prune())."""
    plan = plan_prune(page, reader, procs, me, set_vm, oldest_xmin, mark_unused_now)
    if (plan.set_all_visible and plan.newest_live_xid != INVALID_XID
            and not procs.is_removable(me, plan.newest_live_xid)[0]):
        plan.set_all_visible = False
    plan.do_prune = bool(plan.redirected or plan.dead or plan.unused)
    h = page.header()
    plan.do_hint_prune = h.prune_xid != plan.new_prune_xid or bool(h.flags & PD_PAGE_FULL)
    if plan.lpdead_items:
        plan.set_all_visible = False
    plan.do_set_vm = set_vm and plan.set_all_visible
    if plan.do_set_vm:
        plan.conflict_xid = plan.newest_live_xid
    if plan.do_prune and plan.latest_xid_removed > plan.conflict_xid:
        plan.conflict_xid = plan.latest_xid_removed
    if plan.do_hint_prune:
        page.set_header(prune_xid=plan.new_prune_xid, flags=h.flags & ~PD_PAGE_FULL)
    if plan.do_prune:
        execute(page, plan)
    if plan.do_set_vm:
        page.set_header(flags=page.header().flags | PD_ALL_VISIBLE, prune_xid=INVALID_XID)
    return plan


# -- reading through a chain --

def hot_search(page, offnum, visible):
    """heap_hot_search_buffer(): from the line pointer an index entry names,
    follow the HOT chain and return the first member visible(header)
    accepts, or None. A redirect is followed only at the start; a
    heap-only tuple can't start a chain; each member's xmin must be the
    previous one's xmax. Returns (offset or None, the offsets visited)."""
    at_start, prev_xmax, path = True, None, []
    while 1 <= offnum <= page.max_offset():
        lp = page.item_id(offnum)
        if lp.flags != LP_NORMAL:
            if lp.flags == LP_REDIRECT and at_start:
                path.append(offnum)
                offnum, at_start = lp.off, False
                continue
            break
        t = _header(page, offnum)
        if at_start and is_heap_only(t):
            break
        if prev_xmax is not None and t["xmin"] != prev_xmax:
            break
        path.append(offnum)
        if visible(offnum):
            return offnum, path
        if not is_hot_updated(t):
            break
        offnum, at_start, prev_xmax = t["ctid"][1], False, t["xmax"]
    return None, path


__all__ = ["Horizons", "GlobalVis", "satisfies_vacuum", "plan_prune", "prune_chain", "execute",
           "repair_fragmentation", "compactify_tuples", "prune_opt", "prune_and_freeze",
           "hot_search", "Plan", "Decision", "DEAD", "LIVE", "RECENTLY_DEAD",
           "INSERT_IN_PROGRESS", "DELETE_IN_PROGRESS"]
