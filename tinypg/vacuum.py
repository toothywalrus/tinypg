"""VACUUM: removing dead tuples (lesson 14).

Pruning on read (lesson 13) frees the space of dead row versions, but it
cannot free a line pointer that an index entry points at: a root whose
whole chain is dead stays behind as LP_DEAD. VACUUM (vacuumlazy.c) finishes
the job in three phases:

  I.   scan the heap, pruning each page as a read would, but with a
       horizon fixed when VACUUM started (OldestXmin), and collect the TIDs
       of every LP_DEAD line pointer, new or old, in a sorted store;
  II.  ask each index to delete its entries that point at those TIDs
       (ambulkdelete(), which for a B-tree reads the whole index);
  III. revisit only the heap pages that had LP_DEAD line pointers and mark
       them LP_UNUSED: now nothing points at them, so they can be reused.

Phase III must wait for phase II: a line pointer reused while an index
entry still names it would make that entry find the wrong row. A table
with no index skips II and III, since phase I may mark dead line pointers
unused at once. And when almost nothing is dead (fewer pages with LP_DEAD
line pointers than 2% of the table) VACUUM skips II and III too, and
leaves those LP_DEAD line pointers for a later VACUUM: the bypass.

Either heap pass may find a page whose tuples are all visible to every
snapshot, and mark it so: PD_ALL_VISIBLE in the page header here, and the
visibility map, which lesson 15 adds.

tinypg has no B-tree yet (that is the indexes part of the course): an
index here is the list of its entries' TIDs and keys, in index order, as
pageinspect's bt_page_items() lists a leaf page. Phase II keeps those that
don't point at a dead item.

Left out: freezing (lesson 16), the visibility map fork (lesson 15), the
free space map (lesson 4's record() is all VACUUM adds), the memory limit
on the dead items store that makes VACUUM run phases II and III more than
once on a big table, cleanup locks and lazy_scan_noprune(), truncating
empty pages off the end of the table, the wraparound failsafe, parallel
index vacuuming, and updating pg_class.
"""

from typing import NamedTuple

from .page import LP_DEAD, LP_NORMAL, LP_REDIRECT, LP_UNUSED, PD_ALL_VISIBLE, \
    PD_HAS_FREE_LINES, SIZE_OF_ITEM_ID
from .prune import LIVE, _header, _set_item_id, prune_and_freeze, satisfies_vacuum
from .snapshot import INVALID_XID, xid_precedes
from .visibility import Hints, xmin_committed

BYPASS_THRESHOLD_PAGES = 0.02


class VacuumVis:
    """The horizon VACUUM prunes with. vacuum_get_cutoffs() computes
    OldestXmin from the proc array, ignoring backends that are themselves
    running VACUUM, and the GlobalVis state it then tests with starts from
    the same computation; tinypg's never moves during a VACUUM.
    in_progress() is the proc array's, for HeapTupleSatisfiesVacuum()."""

    def __init__(self, procs, oldest_xmin):
        self.procs = procs
        self.oldest_xmin = oldest_xmin

    def is_removable(self, me, xid, allow_update=True):
        return xid_precedes(xid, self.oldest_xmin), False

    def in_progress(self, xid):
        return self.procs.in_progress(xid)


def oldest_xmin(procs):
    """GetOldestNonRemovableTransactionId() for an ordinary table: the
    oldest xid or snapshot xmin any backend advertises, else the next xid.
    The vacuuming backend is not in procs: PostgreSQL skips backends with
    PROC_IN_VACUUM set."""
    return procs.oldest_nonremovable()


class Index(NamedTuple):
    """An index as VACUUM sees it: a name and its entries, each (tid,
    key), in index order. A tid is (block, offset)."""
    name: str
    entries: list


class Report:
    """What VACUUM (VERBOSE) reports, for the parts tinypg does, with the
    LVRelState counter each line prints."""

    def __init__(self, rel_pages, oldest_xmin):
        self.rel_pages = rel_pages
        self.oldest_xmin = oldest_xmin
        self.scanned_pages = 0
        self.tuples_deleted = 0             # tuples: N removed
        self.live_tuples = 0
        self.recently_dead_tuples = 0       # are dead but not yet removable
        self.lpdead_item_pages = 0          # pages with LP_DEAD items
        self.lpdead_items = 0
        self.new_all_visible_pages = 0
        self.num_index_scans = 0
        self.do_index_vacuuming = True
        self.passes = []                    # per page: (blkno, first pass plan)
        self.index_deleted = {}             # index name -> deleted item offsets
        self.cleanup = []                   # (blkno, unused, all_visible, conflict xid)

    def lines(self):
        """The lines of VACUUM (VERBOSE)'s report that tinypg computes,
        worded as heap_vacuum_rel() words them."""
        pct = 100.0 * self.lpdead_item_pages / self.rel_pages if self.rel_pages else 100.0
        out = [f"index scans: {self.num_index_scans}",
               f"tuples: {self.tuples_deleted} removed,"
               f" {self.live_tuples + self.recently_dead_tuples} remain,"
               f" {self.recently_dead_tuples} are dead but not yet removable",
               f"removable cutoff: {self.oldest_xmin}",
               f"visibility map: {self.new_all_visible_pages} pages set all-visible"]
        if self.do_index_vacuuming:
            what = "index scan needed" if self.num_index_scans else "index scan not needed"
            out.append(f"{what}: {self.lpdead_item_pages} pages from table ({pct:.2f}% of total)"
                       f" had {self.lpdead_items} dead item identifiers removed")
        else:
            out.append(f"index scan bypassed: {self.lpdead_item_pages} pages from table"
                       f" ({pct:.2f}% of total) have {self.lpdead_items} dead item identifiers")
        return out


def lazy_scan_prune(report, blkno, page, reader, vis, dead_items, nindexes):
    """Phase I on one page: heap_page_prune_and_freeze() with VACUUM's
    cutoff (without freezing, here), then the page's LP_DEAD offsets,
    sorted, into the dead items store."""
    was_all_visible = bool(page.header().flags & PD_ALL_VISIBLE)
    plan = prune_and_freeze(page, reader, vis, None, set_vm=True,
                            oldest_xmin=vis.oldest_xmin, mark_unused_now=nindexes == 0)
    if plan.deadoffsets:
        report.lpdead_item_pages += 1
        dead_items[blkno] = sorted(plan.deadoffsets)
    if plan.do_set_vm and not was_all_visible:
        report.new_all_visible_pages += 1
    report.tuples_deleted += plan.ndeleted
    report.lpdead_items += len(plan.deadoffsets)
    report.live_tuples += plan.live_tuples
    report.recently_dead_tuples += plan.recently_dead_tuples
    report.passes.append((blkno, plan))
    return plan


def bypass_index_vacuuming(rel_pages, lpdead_item_pages):
    """lazy_vacuum()'s test: skip phases II and III when fewer pages than
    2% of the table have LP_DEAD items. The threshold is a BlockNumber, so
    the 2% is rounded down: a table of under 100 pages never bypasses.
    (PostgreSQL also requires the dead items to take under 32 MB.)"""
    threshold = int(rel_pages * BYPASS_THRESHOLD_PAGES)
    return lpdead_item_pages < threshold


def bulk_delete(index, dead_items):
    """Phase II for one index: ambulkdelete() with vac_tid_reaped() as the
    callback, which asks the dead items store whether a TID is in it.
    Returns the entries kept and the 1-based positions of those deleted
    (the item offsets on a one-page index, as the WAL record lists them)."""
    kept, deleted = [], []
    for pos, (tid, key) in enumerate(index.entries, 1):
        block, offset = tid
        if offset in dead_items.get(block, ()):
            deleted.append(pos)
        else:
            kept.append((tid, key))
    return Index(index.name, kept), deleted


def page_truncate_line_pointer_array(page):
    """PageTruncateLinePointerArray(): drop LP_UNUSED line pointers from the
    end of the array (never line pointer 1), and say with
    PD_HAS_FREE_LINES whether any unused one is left before them. The
    tuples don't move: LP_DEAD line pointers had no storage to free."""
    h = page.header()
    nunusedend, countdone, sethint = 0, False, False
    for i in range(page.max_offset(), 0, -1):
        used = page.item_id(i).flags != LP_UNUSED
        if not countdone and i > 1:
            if not used:
                nunusedend += 1
            else:
                countdone = True
        elif not used:
            sethint = True
            break
    page.set_header(lower=h.lower - SIZE_OF_ITEM_ID * nunusedend,
                    flags=h.flags | PD_HAS_FREE_LINES if sethint else h.flags & ~PD_HAS_FREE_LINES)


def would_be_all_visible(page, deadoffsets, reader, vis):
    """heap_page_would_be_all_visible(): would the page be all-visible once
    deadoffsets are unused? Every other LP_DEAD line pointer, and every
    tuple that isn't LIVE with XMIN_COMMITTED, says no; so does a newest
    live xmin that some snapshot may still see as running. Returns
    (answer, newest live xmin)."""
    newest_live_xid = INVALID_XID
    hints = Hints(reader, page.header().lsn)
    for off in range(1, page.max_offset() + 1):
        lp = page.item_id(off)
        if lp.flags in (LP_UNUSED, LP_REDIRECT):
            continue
        if lp.flags == LP_DEAD:
            if off not in deadoffsets:
                return False, INVALID_XID
            continue
        verdict, _ = satisfies_vacuum(page, off, reader, vis, hints)
        t = _header(page, off)
        if verdict != LIVE or not xmin_committed(t["infomask"]):
            return False, INVALID_XID
        if newest_live_xid == INVALID_XID or xid_precedes(newest_live_xid, t["xmin"]):
            newest_live_xid = t["xmin"]
    if newest_live_xid != INVALID_XID and not vis.is_removable(None, newest_live_xid)[0]:
        return False, INVALID_XID
    return True, newest_live_xid


def lazy_vacuum_heap_page(report, blkno, page, offsets, reader, vis):
    """Phase III on one page: first decide whether the page will be
    all-visible, then mark the dead items unused, truncate the line
    pointer array and, if so, set PD_ALL_VISIBLE and clear pd_prune_xid.
    PostgreSQL logs it all in one PRUNE_VACUUM_CLEANUP record, which also
    carries the map bit."""
    all_visible, newest = would_be_all_visible(page, offsets, reader, vis)
    for off in offsets:
        assert page.item_id(off).flags == LP_DEAD
        _set_item_id(page, off, 0, LP_UNUSED, 0)            # ItemIdSetUnused()
    page_truncate_line_pointer_array(page)
    if all_visible:
        page.set_header(flags=page.header().flags | PD_ALL_VISIBLE, prune_xid=INVALID_XID)
        report.new_all_visible_pages += 1
    report.cleanup.append((blkno, list(offsets), all_visible, newest))


def heap_vacuum_rel(pages, indexes, reader, vis, index_cleanup="auto"):
    """VACUUM of one table: pages is a list of its pages, changed in
    place; indexes a list of Index. Returns the report and the indexes as
    they are afterwards."""
    report = Report(len(pages), vis.oldest_xmin)
    dead_items = {}
    for blkno, page in enumerate(pages):                # phase I
        report.scanned_pages += 1
        lazy_scan_prune(report, blkno, page, reader, vis, dead_items, len(indexes))
    if not dead_items:
        return report, indexes
    if index_cleanup == "off" or (index_cleanup == "auto" and
                                  bypass_index_vacuuming(len(pages), report.lpdead_item_pages)):
        report.do_index_vacuuming = False
        return report, indexes
    after = []
    for index in indexes:                               # phase II
        kept, deleted = bulk_delete(index, dead_items)
        report.index_deleted[index.name] = deleted
        after.append(kept)
    report.num_index_scans += 1
    for blkno in sorted(dead_items):                    # phase III
        lazy_vacuum_heap_page(report, blkno, pages[blkno], dead_items[blkno], reader, vis)
    return report, after


__all__ = ["VacuumVis", "oldest_xmin", "Index", "Report", "lazy_scan_prune",
           "bypass_index_vacuuming", "bulk_delete", "page_truncate_line_pointer_array",
           "would_be_all_visible", "lazy_vacuum_heap_page", "heap_vacuum_rel"]
