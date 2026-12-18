"""python3 -m tinypg inspect | fsm | trace | compare | trace-layout | trace-toast | trace-fsm
                  | trace-buffers | waldump | trace-wal | checksums | trace-checkpoint
                  | recover | trace-recovery | clog | trace-xact | versions
                  | trace-versions | snapshots | trace-snapshots | visibility | pruning

inspect       print the pages of a table file, tinypg's or PostgreSQL's
fsm           print a free space map file, tinypg's or PostgreSQL's
trace         replay recorded INSERTs, print each page state as JSON (the
              step-through figure in lesson 1 is drawn from this)
compare       replay recorded INSERTs, compare tinypg's pages with PostgreSQL's
trace-layout  how each column of recorded rows is placed in the tuple, as
              JSON (lesson 2's figure)
trace-toast   what the toaster does to recorded rows, step by step, as JSON
              (lesson 3's figure)
trace-fsm     the free space map through lesson 4's recording, as JSON
trace-buffers the buffer pool through lesson 5's recording, as JSON
waldump       read the WAL bytes of lesson 6's recording with tinypg's reader
trace-wal     the WAL and the heap pages through lesson 6's recording, as JSON
checksums     pg_checksum_page() over the data file pages of lesson 7's recording
trace-checkpoint  lesson 7's full-page images, hint and checkpoint, as JSON
recover       lesson 8: crash recovery of a recorded crash
trace-recovery  lesson 8's replay, as JSON
clog          lesson 9: recorded pg_xact files and the records between
trace-xact    lesson 9's sessions and commit log, as JSON
versions      lesson 10: UPDATE and DELETE against PostgreSQL's pages
trace-versions  lesson 10's page through its statements, as JSON
snapshots     lesson 11: the recorded sessions' snapshots, replayed
trace-snapshots  lesson 11's sessions and snapshots, as JSON
visibility    lesson 12: the recorded reads, tuple by tuple
pruning       lesson 13: heap_page_prune_opt() on the recorded reads
vacuum        lesson 14: the recorded VACUUMs, phase by phase
vm            lesson 15: the visibility map through the recorded steps
freeze        lesson 16: the recorded freezing, and the xid jump
btree         lesson 17: CREATE INDEX rebuilt by tinypg, and searches on its pages
btinsert      lesson 18: the inserts of a session made again, splits and all
btdedup       lesson 19: deduplication and bottom-up deletion made again
hash          lesson 20: a hash index grown again, bucket splits and all
gin           lesson 21: a GIN index read: its entries, posting lists and searches
gist          lesson 21: a GiST index on points read: its boxes and searches
parse         lesson 22: the raw parse tree of a SELECT
compare-parser  lesson 22: tinypg's trees and syntax errors against the server's
"""

import argparse
import base64
import hashlib
import json
import os
import re
import tempfile

from .heapfile import HeapFile
from .heaptuple import (SIZEOF_HEAP_TUPLE_HEADER, Toasted, deform_tuple, fill_tuple,
                        make_desc, read_header, to_datums)
from .page import BLCKSZ, Page, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, maxalign
from .toast import TOAST_DESC, ToastRel, detoast
from .types import ALIGN, coerce, literal
from . import varatt


def lsn_text(lsn):
    return f"{lsn >> 32:X}/{lsn & 0xFFFFFFFF:08X}"


def value_text(v):
    if isinstance(v, str) and len(v) > 40:     # long text: its start and length
        return literal(v[:16] + "...") + f" ({len(v)} chars)"
    return repr(v) if isinstance(v, Toasted) else literal(v)


def row_text(values):
    return "(" + ", ".join(value_text(v) for v in values) + ")"


def page_state(page, desc, detoast_fn=None):
    """One page as plain data: header fields and every item."""
    h = page.header()
    items = []
    for offnum in range(1, page.max_offset() + 1):
        lp = page.item_id(offnum)
        tup = page.get_item(offnum)
        items.append({"lp": offnum, "off": lp.off, "flags": lp.flags,
                      "len": lp.len, **read_header(tup),
                      "values": deform_tuple(tup, desc, detoast_fn)})
    return {"lsn": h.lsn, "checksum": h.checksum, "flags": h.flags,
            "lower": h.lower, "upper": h.upper, "special": h.special,
            "pagesize_version": h.pagesize_version,
            "prune_xid": h.prune_xid, "items": items}


def cmd_inspect(args):
    types = args.types.split(",")
    with open(args.file, "rb") as f:
        raw = f.read()
    detoast_fn = None
    if args.toast:              # read out-of-line values from this TOAST file
        toast = ToastRel(HeapFile(args.toast, TOAST_DESC), None, None)
        detoast_fn = lambda datum: detoast(datum, toast)  # noqa: E731
    for blkno in range(len(raw) // BLCKSZ):
        if args.block is not None and blkno != args.block:
            continue
        s = page_state(Page(raw[blkno * BLCKSZ:(blkno + 1) * BLCKSZ]), make_desc(types),
                       detoast_fn)
        print(f"block {blkno}: lsn {lsn_text(s['lsn'])} checksum {s['checksum']}"
              f" flags {s['flags']} lower {s['lower']} upper {s['upper']}"
              f" special {s['special']} pagesize_version {s['pagesize_version']}"
              f" prune_xid {s['prune_xid']}")
        print(" lp  off  len  xmin  xmax  ctid    infomask2  infomask  hoff  row")
        for it in s["items"][:args.limit]:
            ctid = f"({it['ctid'][0]},{it['ctid'][1]})"
            print(f"{it['lp']:3} {it['off']:4} {it['len']:4} {it['xmin']:5}"
                  f" {it['xmax']:5}  {ctid:7} {it['infomask2']:9} {it['infomask']:9}"
                  f" {it['hoff']:5}  {row_text(it['values'])}")
        if len(s["items"]) > args.limit:
            print(f"... {len(s['items']) - args.limit} more")


def fixture_tables(fixture):
    """(name, table fixture) pairs: lesson 1's fixture is one table, later
    ones have several under "tables"."""
    if "tables" in fixture:
        return list(fixture["tables"].items())
    return [(fixture["table"], fixture)]


# The vocabulary of the "words" recipe (lesson 3's text that compresses
# like prose: repeated words, no long repeats).
WORDS = ["the", "page", "tuple", "header", "varlena", "chunk", "toast", "pointer",
         "compress", "value", "table", "index", "heap", "line", "offset", "block",
         "free", "space", "map", "log"]


def fixture_value(v):
    """A recorded value; long ones are recipes, built as the recording
    script's SQL builds them (tools/record_toast.py)."""
    if not isinstance(v, dict):
        return v
    kind, args = next(iter(v.items()))
    if kind == "repeat":
        return args[0] * args[1]
    if kind == "sha256_base64":
        return "".join(base64.b64encode(hashlib.sha256(str(i).encode()).digest()).decode()
                       for i in range(args[0], args[1] + 1))
    if kind == "words":
        return " ".join(WORDS[(i * i * 31 + i * 7) % len(WORDS)] for i in range(1, args + 1))
    raise ValueError(f"unknown recipe {kind}")


def replay(fixture, path, on_insert=None, trace_row=None):
    """Run one table's recorded INSERTs through tinypg, with the server's
    xids and, for its TOAST relation, the server's value OIDs.
    trace_row: (n, callback) passes callback to the toaster for row n."""
    toast = None
    if fixture.get("toast", {}).get("relid"):
        oids = iter([o for ins in fixture["inserts"] for o in ins.get("toast_oids", [])])
        toast = ToastRel(HeapFile(path + "_toast", TOAST_DESC), fixture["toast"]["relid"],
                         lambda: next(oids))
    cols = fixture.get("columns") or fixture["types"]
    if "default_toast_compression" in fixture:
        # attcompression "" means: default_toast_compression, at INSERT time
        default = {"pglz": "p", "lz4": "l"}[fixture["default_toast_compression"]]
        cols = [{**c, "compression": c["compression"] or default} for c in cols]
    table = HeapFile(path, cols, toast)
    n = 0
    for ins in fixture["inserts"]:
        table.new_session()           # the recorder ran each INSERT in its own psql
        for row in ins["rows"]:
            n += 1
            row = [coerce(a.type.name, fixture_value(v)) for a, v in zip(table.desc, row)]
            trace = trace_row[1] if trace_row and trace_row[0] == n else None
            tid = table.insert(row, xid=ins["xid"], trace=trace)
            if on_insert:
                on_insert(table, tid, row, ins)
    return table


def cmd_trace(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    fixture["inserts"] = fixture["inserts"][:args.inserts]
    frames = []

    def record(table, tid, row, ins):
        s = page_state(table.read_page(tid[0]), table.desc)
        new = s["items"][tid[1] - 1]
        frames.append({
            "caption": (f"INSERT {row_text(row)}, xid {ins['xid']}: line pointer"
                        f" {tid[1]} at bytes {s['lower'] - SIZE_OF_ITEM_ID}-"
                        f"{s['lower'] - 1}, tuple at {new['off']}"
                        f" ({new['len']} bytes). lower {s['lower']},"
                        f" upper {s['upper']}."),
            "block": tid[0], "lower": s["lower"], "upper": s["upper"],
            "special": s["special"], "prune_xid": s["prune_xid"],
            "items": [{"lp": it["lp"], "off": it["off"], "len": it["len"],
                       "ctid": list(it["ctid"]), "row": row_text(it["values"]),
                       "new": it["lp"] == tid[1]} for it in s["items"]],
            "pg": {"lower": ins["pd_lower"], "upper": ins["pd_upper"]},
        })

    empty = Page().header()                   # the page PageInit() makes
    frames.append({
        "caption": (f"A new page, as PageInit() leaves it: lower {empty.lower},"
                    f" upper {empty.upper}, no line pointers, no tuples."),
        "block": 0, "lower": empty.lower, "upper": empty.upper,
        "special": empty.special, "prune_xid": empty.prune_xid,
        "items": [], "pg": None})
    with tempfile.TemporaryDirectory() as d:
        replay(fixture, os.path.join(d, "t"), record)
    head = {"blcksz": BLCKSZ, "header": SIZE_OF_PAGE_HEADER,
            "source": f"python3 -m tinypg trace {args.fixture} --inserts {args.inserts}"}
    # One frame per line, so a re-recorded trace diffs readably.
    print(json.dumps(head)[:-1] + ', "frames": [')
    print(",\n".join(json.dumps(f) for f in frames))
    print("]}")


HEADER_FIELDS = [(0, 8, "pd_lsn"), (8, 10, "pd_checksum"), (10, 12, "pd_flags"),
                 (12, 14, "pd_lower"), (14, 16, "pd_upper"),
                 (16, 18, "pd_special"), (18, 20, "pd_pagesize_version"),
                 (20, 24, "pd_prune_xid")]


def region(off, page):
    """The field, line pointer or tuple that byte off belongs to: (name, lo, hi)."""
    for lo, hi, name in HEADER_FIELDS:
        if lo <= off < hi:
            return name, lo, hi
    if off < page.header().lower:
        n = (off - SIZE_OF_PAGE_HEADER) // SIZE_OF_ITEM_ID
        lo = SIZE_OF_PAGE_HEADER + n * SIZE_OF_ITEM_ID
        return f"line pointer {n + 1}", lo, lo + SIZE_OF_ITEM_ID
    for offnum in range(1, page.max_offset() + 1):
        lp = page.item_id(offnum)
        if lp.off <= off < lp.off + lp.len:
            return f"tuple {offnum}", lp.off, lp.off + lp.len
    return "free space", off, off + 1


def compare_pages(theirs, mine, label="block"):
    """Byte-by-byte, page by page; print a line per page and per region
    that differs. Returns the number of differing bytes."""
    total = 0
    for blkno, (pg, tiny) in enumerate(zip(theirs, mine)):
        differ = [i for i in range(BLCKSZ) if pg.data[i] != tiny.data[i]]
        total += len(differ)
        print(f"{label} {blkno}: {pg.max_offset()} tuples,"
              f" {BLCKSZ - len(differ)} of {BLCKSZ} bytes identical")
        regions = {}
        for i in differ:
            regions.setdefault(region(i, pg), []).append(i)
        for (name, lo, hi), offs in regions.items():
            print(f"  {name} (bytes {lo}-{hi - 1}): postgres {pg.data[lo:hi].hex()},"
                  f" tinypg {tiny.data[lo:hi].hex()}; {len(offs)} bytes differ")
    return total


def fsm_differences(theirs, mine):
    """FSM pages, byte by byte: one line for all of them, then a line per
    field that differs (a header field, fp_next_slot, or a tree node)."""
    from .fsm import CONTENTS, NODES
    regions, same = {}, 0
    for blkno, (pg, tiny) in enumerate(zip(theirs, mine)):
        for i in range(BLCKSZ):
            if pg.data[i] == tiny.data[i]:
                same += 1
                continue
            if i < CONTENTS:
                name = next(n for lo, hi, n in HEADER_FIELDS if lo <= i < hi)
            else:
                name = "fp_next_slot" if i < NODES else f"node {i - NODES}"
            regions.setdefault((blkno, name), []).append(i)
    lsn_only = all(name == "pd_lsn" for _, name in regions)
    print(f"  FSM: PostgreSQL {len(theirs)} pages, tinypg {len(mine)};"
          f" {same} of {BLCKSZ * min(len(theirs), len(mine))} bytes identical"
          + (", all but pd_lsn" if regions and lsn_only else ""))
    for (blkno, name), offs in regions.items():
        if name != "pd_lsn":
            print(f"    block {blkno} {name}: postgres {theirs[blkno].data[offs[0]]},"
                  f" tinypg {mine[blkno].data[offs[0]]}")
    return len(regions)


def replay_fsm(fixture, d, step):
    """Lesson 4's fixture: one INSERT of many rows, a DELETE and VACUUM,
    then one-row INSERTs from new sessions. tinypg replays the INSERTs; for
    VACUUM, which it does not have yet, it takes the heap pages the server's
    VACUUM left and does only VACUUM's part in the map: record each page's
    free space, then bring the upper levels up to date. step(event, table,
    info) is called after each row, after VACUUM, and after each one-row
    INSERT, with the search path it took when tracing."""
    table = HeapFile(os.path.join(d, "cards"), fixture["columns"])
    bulk = fixture["bulk"]
    table.new_session()
    for n, row in enumerate(bulk["rows"], 1):
        row = [coerce(a.type.name, fixture_value(v)) for a, v in zip(table.desc, row)]
        tid = table.insert(row, xid=bulk["xid"])
        step("row", table, {"n": n, "tid": tid, "last": n == len(bulk["rows"])})
    with open(table.path, "wb") as f:                 # the heap as VACUUM left it
        f.write(b"".join(bytes.fromhex(h) for h in fixture["vacuum"]["heap"]))
    for blk in range(table.nblocks()):
        table.fsm.record(blk, table.read_page(blk).heap_free_space())
    table.fsm.vacuum_range(0, table.nblocks())
    step("vacuum", table, {})
    for ins in fixture["singles"]:
        table.new_session()
        row = [coerce(a.type.name, fixture_value(v)) for a, v in zip(table.desc, ins["rows"][0])]
        table.fsm.trace = []
        tid = table.insert(row, xid=ins["xid"])
        visits, table.fsm.trace = table.fsm.trace, None
        step("single", table, {"ins": ins, "row": row, "tid": tid, "visits": visits})
    return table


def compare_fsm_fixture(fixture, d):
    def pages(hexes):
        return [Page(bytes.fromhex(h)) for h in hexes]

    def mine(f):
        return [f.read_page(b) if hasattr(f, "read_page") else f.peek(b).page
                for b in range(f.nblocks())]

    def step(event, table, info):
        if event == "row" and info["last"]:
            bulk = fixture["bulk"]
            print(f"one INSERT of {info['n']} rows: PostgreSQL wrote {len(bulk['heap'])} heap"
                  f" pages and {len(bulk['fsm'])} FSM pages, tinypg {table.nblocks()} and"
                  f" {table.fsm.nblocks()}")
            compare_pages(pages(bulk["heap"]), mine(table))
            fsm_differences(pages(bulk["fsm"]), mine(table.fsm))
        elif event == "vacuum":
            print("DELETE and VACUUM: tinypg records the free space of the server's"
                  " vacuumed pages, then updates the upper levels")
            fsm_differences(pages(fixture["vacuum"]["fsm"]), mine(table.fsm))
        elif event == "single":
            ins, tid = info["ins"], info["tid"]
            same = "same" if list(tid) == ins["ctid"] else "DIFFERENT"
            print(f"new session, INSERT ({info['row'][0]}, ...): PostgreSQL chose"
                  f" ({ins['ctid'][0]},{ins['ctid'][1]}), tinypg ({tid[0]},{tid[1]}) ({same})")
            fsm_differences(pages(ins["fsm"]), mine(table.fsm))

    table = replay_fsm(fixture, d, step)
    print("the heap after the one-row INSERTs:")
    compare_pages(pages(fixture["final_heap"]), mine(table))


def replay_buffers(fixture, step):
    """Lesson 5's fixture: a pool of shared buffers seeded with the
    server's pg_buffercache snapshot and its clock hand (inferred by the
    recorder), then the recorded steps: one-block reads, a pin held by a
    cursor, pg_buffercache_mark_dirty() and pg_buffercache_evict().
    step(n, st, pool, info) is called after each, with tinypg's EXPLAIN-like
    counts and what the clock sweep did."""
    from .bufmgr import (BM_DIRTY, BM_PERMANENT, BM_TAG_VALID, BM_VALID,
                         BUF_USAGECOUNT_SHIFT, Backend, BufferTag, MAIN_FORKNUM,
                         RelFileLocator, SharedBuffers)

    class NoFiles:
        """Reads give an empty page and writes are only counted: the replay
        is about which buffer holds what, not about the bytes."""
        def read(self, tag):
            return bytes(BLCKSZ)

        def write(self, tag, data):
            pass

    pool = SharedBuffers(fixture["nbuffers"], NoFiles())
    for d, row in zip(pool.descs, fixture["start"]):
        if row["tag"] is not None:
            d.tag = BufferTag(*row["tag"])
            pool.table[d.tag] = d.buf_id
            d.state = (BM_TAG_VALID | BM_VALID | BM_PERMANENT
                       | (BM_DIRTY if row["isdirty"] else 0)
                       | row["usagecount"] << BUF_USAGECOUNT_SHIFT)
    pool.next_victim = fixture["hand"]
    backend = Backend(pool)
    rel = RelFileLocator(*fixture["locator"])
    cursor = None

    def buffer_of(block):
        return pool.table[BufferTag(rel.spc, rel.db, rel.rel, MAIN_FORKNUM, block)]

    for n, st in enumerate(fixture["steps"]):
        before = dict(pool.stats)
        pool.trace = []
        result = None
        hand = pool.next_victim
        if st["do"] == "read":
            buf = backend.read_buffer(rel, MAIN_FORKNUM, st["block"])
            backend.release(buf)
        elif st["do"] == "pin":
            cursor = backend.read_buffer(rel, MAIN_FORKNUM, st["block"])
        elif st["do"] == "unpin":
            backend.release(cursor)
        elif st["do"] == "mark_dirty":
            result = pool.mark_dirty_unpinned(buffer_of(st["block"]), backend)
        elif st["do"] == "evict":
            result = pool.evict_unpinned(buffer_of(st["block"]), backend)
        counts = {k: pool.stats[k] - before[k] for k in ("hit", "read", "written")
                  if pool.stats[k] != before[k]}
        step(n, st, pool, {"counts": counts, "sweep": pool.trace, "hand": hand,
                           "result": result})
        pool.trace = None
    return pool


def buffer_rows(snapshot, fixture):
    """pg_buffercache rows as short text: 'books 3 u=1 pinned dirty'."""
    out = []
    for r in snapshot:
        if r["tag"] is None:
            out.append("(empty)")
            continue
        name = fixture["names"].get(str(r["tag"][2]), str(r["tag"][2]))
        fork = {0: "", 1: " fsm", 2: " vm"}.get(r["tag"][3], " init")
        out.append(f"{name}{fork} {r['tag'][4]} u={r['usagecount']}"
                   + (" pinned" if r["pinning_backends"] else "")
                   + (" dirty" if r["isdirty"] else ""))
    return out


def compare_buffers_fixture(fixture):
    print(f"a pool of {fixture['nbuffers']} buffers, seeded from pg_buffercache; clock hand"
          f" at buffer {fixture['hand'] + 1} (inferred)")
    total = 0

    def step(n, st, pool, info):
        nonlocal total
        mine, theirs = pool.snapshot(), st["after"]
        what = st["do"] + (f" block {st['block']}" if "block" in st else "")
        if st["do"] == "read":
            pg = st["explain"]
            what += (f": PostgreSQL {' '.join(f'{k}={v}' for k, v in pg.items())},"
                     f" tinypg {' '.join(f'{k}={v}' for k, v in info['counts'].items())}")
            if pg != info["counts"]:
                what += " (DIFFERENT)"
                total += 1
        diff = [k for k in range(len(mine)) if mine[k] != theirs[k]]
        total += len(diff)
        print(f"{n:2}. {what}; all {len(mine)} buffers "
              + ("the same" if not diff else f"DIFFER in {len(diff)}"))
        for k in diff:
            a, b = buffer_rows([theirs[k]], fixture)[0], buffer_rows([mine[k]], fixture)[0]
            print(f"      buffer {k + 1}: postgres {a}, tinypg {b}")

    replay_buffers(fixture, step)
    print("every step the same" if total == 0 else f"{total} differences")
    return total


def buffer_cells(snapshot, fixture):
    """The pg-buffers figure's view of a pool: name, block, usage, pins, dirty."""
    cells = []
    for r in snapshot:
        if r["tag"] is None:
            cells.append(None)
            continue
        name = fixture["names"].get(str(r["tag"][2]), str(r["tag"][2]))
        cells.append({"name": name + {0: "", 1: " fsm", 2: " vm"}.get(r["tag"][3], " init"),
                      "block": r["tag"][4], "usage": r["usagecount"],
                      "pins": r["pinning_backends"], "dirty": r["isdirty"]})
    return cells


def cmd_trace_buffers(args):
    """Frames for lesson 5's figure: the pool after each recorded step."""
    with open(args.fixture) as f:
        fixture = json.load(f)
    start = buffer_cells(fixture["start"], fixture)
    # Say what the pool holds rather than assume it: the warm-up's last
    # statement can leave a page of the table itself in a buffer.
    ours = [(i, r["tag"][4]) for i, r in enumerate(fixture["start"])
            if r["tag"] is not None and r["tag"][2] == fixture["relfilenode"]]
    empty = sum(r["tag"] is None for r in fixture["start"])
    held = fixture["nbuffers"] - empty - len(ours)
    parts = [f"{held} holding catalog pages"]
    if ours:
        parts.append(", ".join(f"buffer {i + 1} holding {fixture['table']} block {b}"
                               for i, b in ours))
    if empty:
        parts.append(f"{empty} empty")
    frames = [{"caption": (
        f"The pool after the session's warm-up: {fixture['nbuffers']} buffers, "
        + " and ".join(parts) + f". The clock hand (inferred) points at"
        f" buffer {fixture['hand'] + 1}: the next buffer the sweep will look at."),
        "buffers": start, "hand": fixture["hand"], "marks": {}, "pg": None}]
    prev = start

    def label(c):
        return f"{c['name']} block {c['block']}" if c else "nothing"

    def step(n, st, pool, info):
        nonlocal prev
        if st["do"] == "show":
            return
        cells = buffer_cells(pool.snapshot(), fixture)
        marks, text = {}, ""
        decs = [b for a, b in info["sweep"] if a == "decrement"]
        skips = sorted({b for a, b in info["sweep"] if a == "pinned"})
        victim = next((b for a, b in info["sweep"] if a == "victim"), None)
        for b in decs:
            marks[b] = "dec"
        for b in skips:
            marks[b] = "skip"
        if st["do"] == "read":
            name = f"books block {st['block']}"
            if victim is None:
                b = next(k for k, c in enumerate(cells) if c and c["name"] == "books"
                         and c["block"] == st["block"])
                marks[b] = "hit"
                cap = (f"Read {name}: a hit. The buffer table points at buffer {b + 1};"
                       f" pinning it " + (f"raises its usage count to {cells[b]['usage']}."
                                          if prev[b]["usage"] < cells[b]["usage"] else
                                          "leaves its usage count at 5, the maximum.")
                       + " The hand does not move.")
            else:
                marks[victim] = "victim"
                def nums(bs):
                    bs = [str(b + 1) for b in bs]
                    return bs[0] if len(bs) == 1 else ", ".join(bs[:-1]) + " and " + bs[-1]
                if not decs and not skips:
                    cap = (f"Read {name}: a miss. Buffer {victim + 1}, under the hand, is"
                           f" unpinned with usage count 0, so it is the victim; it held"
                           f" {label(prev[victim])}.")
                else:
                    cap = f"Read {name}: a miss. From buffer {info['hand'] + 1}, the hand"
                    if decs and len(set(decs)) == len(decs) and len(decs) <= 6:
                        cap += (f" lowers the usage count of buffer{'s' if len(decs) > 1 else ''}"
                                f" {nums(decs)}")
                    elif decs:
                        cap += (f" lowers the usage counts of {len(set(decs))} buffers"
                                + (f", {len(decs)} times in all" if len(set(decs)) != len(decs) else ""))
                    if skips:
                        cap += (f"{',' if decs else ''} passes pinned buffer {nums(skips)}"
                                f" without lowering it")
                    cap += (f", and stops at buffer {victim + 1}, unpinned with usage count 0;"
                            f" it held {label(prev[victim])}.")
                if "written" in info["counts"]:
                    cap += " That page was dirty, so it is written out first."
                cap += f" Now the buffer holds {name}, usage count 1."
            pg = {"explain": st["explain"], "tinypg": info["counts"]}
        elif st["do"] == "pin":
            b = next(k for k, c in enumerate(cells) if c and c["name"] == "books"
                     and c["block"] == st["block"])
            marks[b] = "hit"
            cap = (f"A cursor fetches the row at ({st['block']},1) and keeps its buffer pinned:"
                   f" buffer {b + 1} now has one pinning backend, and the pin raised its usage"
                   f" count to {cells[b]['usage']}.")
            pg = None
        elif st["do"] == "mark_dirty":
            b = next(k for k, c in enumerate(cells) if c and c["name"] == "books"
                     and c["block"] == st["block"])
            marks[b] = "hit"
            cap = (f"pg_buffercache_mark_dirty() marks buffer {b + 1} ({label(cells[b])})"
                   f" dirty. Its usage count stays {cells[b]['usage']}: the function pins it"
                   f" without counting a use.")
            pg = None
        elif st["do"] == "evict":
            b = next(k for k, c in enumerate(cells) if c and c["name"] == "books"
                     and c["block"] == st["block"])
            marks[b] = "skip"
            cap = (f"pg_buffercache_evict() on buffer {b + 1} ({label(cells[b])}) refuses:"
                   f" a pinned buffer cannot be evicted. tinypg's evict_unpinned() refuses"
                   f" too.")
            pg = None
        else:
            b = next(k for k, c in enumerate(cells) if c and c["name"] == "books"
                     and c["block"] == st["block"])
            marks[b] = "hit"
            cap = (f"CLOSE and COMMIT drop the cursor's pin: buffer {b + 1} has no pinning"
                   f" backend, and the next sweep that reaches it will lower its usage count.")
            pg = None
        same = cells == buffer_cells(st["after"], fixture)
        frames.append({"caption": cap, "buffers": cells, "hand": pool.next_victim,
                       "marks": {str(k): v for k, v in marks.items()},
                       "pg": dict(pg or {}, same=same)})
        prev = cells

    replay_buffers(fixture, step)
    head = {"source": f"python3 -m tinypg trace-buffers {args.fixture}"}
    print(json.dumps(head)[:-1] + ', "frames": [')
    print(",\n".join(json.dumps(f) for f in frames))
    print("]}")



# ---- lesson 6: the write-ahead log ----

def fixture_wal_reader(fixture, key=None):
    """get(pos, n) over the WAL bytes the recorder read from the server."""
    f = fixture[key] if key else fixture
    data, base = bytes.fromhex(f["wal"]), f["start"]

    def get(pos, n):
        assert base <= pos and pos + n <= base + len(data), "outside the recorded bytes"
        return data[pos - base:pos - base + n]
    return get


def server_records(fixture):
    from .wal import next_start, read_record
    get, seg = fixture_wal_reader(fixture), fixture["seg_size"]
    recs, pos = [], fixture["start"]
    while pos < fixture["end"]:
        r = read_record(get, pos, seg)
        recs.append(r)
        pos = next_start(r.end, seg)
    return recs


def record_kind(r):
    from .wal import RMGR_NAMES, XLOG_HEAP_INIT_PAGE
    name = RMGR_NAMES.get(r.rmid, str(r.rmid))
    if r.rmid == 10:
        return name + (" INSERT+INIT" if r.info & XLOG_HEAP_INIT_PAGE else " INSERT")
    if r.rmid == 1 and r.info & 0x70 in (0x00, 0x20):
        return name + (" COMMIT" if r.info & 0x70 == 0 else " ABORT")
    if r.rmid == 3 and r.info & 0xF0 == 0:
        return name + " ZEROPAGE"
    if r.rmid == 0:
        kinds = {0x10: "CHECKPOINT_ONLINE", 0xA0: "FPI_FOR_HINT", 0xE0: "CHECKPOINT_REDO"}
        return name + " " + kinds.get(r.info & 0xF0, f"info 0x{r.info:02X}")
    if r.rmid == 8 and r.info & 0xF0 == 0x10:
        return name + " RUNNING_XACTS"
    return f"{name} info 0x{r.info:02X}"


def record_fields(r):
    """A record's fields as [name, value] pairs, for printing and figures."""
    import datetime
    import struct
    from .wal import lsn_text, unix_time
    flags = {0x40: "WILL_INIT", 0x20: "HAS_DATA", 0x80: "SAME_REL", 0x10: "HAS_IMAGE"}
    out = [["xl_tot_len", str(r.tot_len)], ["xl_xid", str(r.xid)],
           ["xl_prev", lsn_text(r.prev)], ["xl_info", f"0x{r.info:02X}"],
           ["xl_rmid", f"{r.rmid} ({record_kind(r).split()[0]})"],
           ["xl_crc", f"0x{r.crc:08X}" + (" (checks out)" if r.crc_ok else " (WRONG)")]]
    for b in r.blocks:
        fl = "|".join(v for k, v in flags.items() if b["flags"] & k) or "none"
        out.append([f"block {b['id']}", f"rel {'/'.join(map(str, b['locator']))}, fork "
                    f"{b['fork']}, block {b['block']}; {fl}; {b['data_length']} bytes of data"])
    if r.rmid == 10:
        off, fl = struct.unpack_from("<HB", r.main)
        out.append(["main data", f"xl_heap_insert: offnum {off}, flags 0x{fl:02X}"])
    elif r.rmid == 0 and r.info & 0xF0 == 0xE0:
        out.append(["main data", f"xl_checkpoint_redo: wal_level {struct.unpack('<i', r.main)[0]}"])
    elif r.rmid == 0 and r.info & 0xF0 == 0x10:
        from .checkpoint import CheckPoint
        cp = CheckPoint.unpack(r.main)
        out.append(["main data", f"CheckPoint: redo {lsn_text(cp.redo)}, next xid"
                    f" {cp.next_xid}, next OID {cp.next_oid}, oldest active xid"
                    f" {cp.oldest_active_xid}"])
    elif r.rmid == 1:
        ts, = struct.unpack_from("<q", r.main)
        when = datetime.datetime.fromtimestamp(unix_time(ts), datetime.timezone.utc)
        out.append(["main data", f"xact_time {ts} ({when:%Y-%m-%d %H:%M:%S.%f} UTC)"])
    return out


def cmd_waldump(args):
    """Read the server's WAL bytes in a lesson 6 fixture with tinypg's reader."""
    from .wal import (PAGE_HEADER, SIZE_OF_XLOG_RECORD, XLOG_BLCKSZ, lsn_text)
    with open(args.fixture) as f:
        fixture = json.load(f)
    get = fixture_wal_reader(fixture)
    recs = server_records(fixture)
    print(f"{fixture['end'] - fixture['start']} bytes of WAL from {lsn_text(fixture['start'])}"
          f" to {lsn_text(fixture['end'])}, read from the segment file: {len(recs)} records")
    for r in recs:
        print(f"{lsn_text(r.start)}  {record_kind(r):20} xid {r.xid}  length {r.tot_len}"
              f"  prev {lsn_text(r.prev)}  CRC {'ok' if r.crc_ok else 'WRONG'}")
        page = (r.start // XLOG_BLCKSZ + 1) * XLOG_BLCKSZ
        if r.pages_crossed:
            magic, info, tli, addr, rem = PAGE_HEADER.unpack(get(page, PAGE_HEADER.size))
            print(f"    continues after the page header at {lsn_text(page)}: xlp_magic"
                  f" 0x{magic:04X}, xlp_info 0x{info:04X}, xlp_pageaddr {lsn_text(addr)},"
                  f" xlp_rem_len {rem}")
    r = recs[0]
    print(f"\nthe first record, field by field:")
    for name, val in record_fields(r):
        print(f"  {name:11} {val}")
    raw = r.raw
    print(f"\nits {r.tot_len} bytes:")
    hb = len(raw) - sum(len(b['data']) for b in r.blocks) - len(r.main)
    parts = [("XLogRecord", raw[:SIZE_OF_XLOG_RECORD]),
             ("block 0 header", raw[24:28]), ("RelFileLocator", raw[28:40]),
             ("BlockNumber", raw[40:44]), ("main data header", raw[44:hb]),
             ("xl_heap_header", r.blocks[0]["data"][:5]),
             ("tuple from t_bits", r.blocks[0]["data"][5:]),
             ("xl_heap_insert", r.main)]
    for name, b in parts:
        h = b.hex(" ")
        if len(b) > 16:
            h = b[:16].hex(" ") + f" ... ({len(b)} bytes)"
        print(f"  {name:18} {h}")


def replay_wal(fixture, d, step=None):
    """Lesson 6's fixture: insert the recorded rows with the recorded xid
    through a pool and a WAL that continues the server's log where the
    transaction began, commit with the commit time the server wrote, then
    the second transaction's row and the eviction of its page.
    step(kind, info) is called after each insert, the commit and the
    eviction."""
    from .bufmgr import FileSmgr, RelFileLocator, SharedBuffers
    from .wal import WAL, log_commit
    import struct
    pool = SharedBuffers(16, FileSmgr())
    wal = WAL(fixture["start"], fixture["prev"], fixture["tli"], fixture["sysid"],
              fixture["seg_size"])
    wal.flushed = fixture["flush_during"]   # as far as the server's log was flushed
    pool.wal = wal
    table = HeapFile(os.path.join(d, "notes"), fixture["columns"], pool=pool,
                     locator=RelFileLocator(*fixture["locator"]), wal=wal)
    for n, row in enumerate(fixture["rows"]):
        tid = table.insert(row, fixture["xid"])
        step and step("insert", {"n": n, "tid": tid, "wal": wal, "table": table, "pool": pool})
    commit_time, = struct.unpack("<q", server_records(fixture)[-1].main)
    log_commit(wal, fixture["xid"], commit_time)
    step and step("commit", {"wal": wal, "table": table, "pool": pool})
    f = fixture["flush"]
    table.new_session()
    wal.insert_lsn, wal.prev_lsn, wal.flushed = f["start"], f["prev"], f["flush_before"]
    tid = table.insert(f["row"], f["xid"])
    step and step("insert2", {"tid": tid, "wal": wal, "table": table, "pool": pool})
    buf = pool.table[next(t for t in pool.table if t.block == tid[0])]
    evicted, flushed = pool.evict_unpinned(buf, table.backend)
    step and step("evict", {"buf": buf, "evicted": evicted, "flushed": flushed, "wal": wal,
                            "table": table, "pool": pool})
    return wal, table, pool


def compare_wal_fixture(fixture):
    """Returns the number of differences."""
    from .wal import lsn_text, read_record
    bad = 0
    theirs = server_records(fixture)
    with tempfile.TemporaryDirectory() as d:
        seen = {}

        def step(kind, info):
            if kind == "insert2":
                seen["page_lsn"] = info["table"].read_page(info["tid"][0]).header().lsn
                seen["flushed"] = info["wal"].flushed
            if kind == "commit":
                seen["pages"] = [info["table"].read_page(b)
                                 for b in range(info["table"].nblocks())]
            if kind == "evict":
                seen["after"] = info["wal"].flushed
        wal, table, pool = replay_wal(fixture, d, step)
        with open(os.path.join(d, "notes"), "rb") as fh:
            fh.seek(BLCKSZ * fixture["flush"]["block"])
            file_lsn = Page(fh.read(BLCKSZ)).header().lsn
    mine = wal.records[:len(theirs)]
    print(f"transaction {fixture['xid']}: {len(fixture['rows'])} rows, then COMMIT;"
          f" tinypg's log starts at {lsn_text(fixture['start'])}, xl_prev"
          f" {lsn_text(fixture['prev'])}, as the server's did")
    for (start, end, rec), r, pr in zip(mine, theirs, fixture["records"]):
        same = start == r.start and end == pr["end"] and rec == r.raw
        bad += not same
        print(f"  {lsn_text(start)}  {record_kind(r):20} {len(rec):5} bytes, ends"
              f" {lsn_text(end)}: {'the same' if same else 'DIFFERENT'}")
    data = bytes.fromhex(fixture["wal"])
    ours = wal.read(fixture["start"], fixture["end"])
    same = ours == data
    bad += not same
    print(f"all {len(data)} bytes from {lsn_text(fixture['start'])} to"
          f" {lsn_text(fixture['end'])}, page headers and padding included:"
          f" {'the same' if same else 'DIFFERENT'}")
    for b, (hx, p) in enumerate(zip(fixture["pages"], seen["pages"])):
        theirs_p = Page(bytes.fromhex(hx))
        a, m = bytearray(theirs_p.data), bytearray(p.data)
        a[8:10] = m[8:10] = b"\0\0"                 # pd_checksum: set only on write
        ok = a == m
        bad += not ok
        print(f"heap block {b}: pd_lsn {lsn_text(p.header().lsn)}, PostgreSQL's"
              f" {lsn_text(theirs_p.header().lsn)}; the whole page"
              f" {'the same' if ok else 'DIFFERENT'} (pd_checksum aside)")
    f = fixture["flush"]
    start, end, rec = wal.records[-1]
    r = read_record(fixture_wal_reader(fixture, "flush"), f["start"], fixture["seg_size"])
    same = (start, end, rec) == (r.start, f["end"], r.raw)
    bad += not same
    print(f"transaction {f['xid']}: one row, {lsn_text(start)} {record_kind(r)}"
          f" {len(rec)} bytes: {'the same' if same else 'DIFFERENT'}")
    checks = [("page LSN", seen["page_lsn"], f["page_lsn"]),
              ("page LSN in the file after it", file_lsn, f["file_lsn"])]
    for name, m, t in checks:
        bad += m != t
        print(f"  {name}: tinypg {lsn_text(m)}, PostgreSQL {lsn_text(t)}")
    ok = seen["flushed"] < seen["page_lsn"] <= seen["after"]
    bad += not ok
    print(f"  evicting the buffer flushed tinypg's log from {lsn_text(seen['flushed'])} to"
          f" {lsn_text(seen['after'])} before writing the page"
          f" (PostgreSQL's: to {lsn_text(f['flush_after'])})")
    print("every record the same" if not bad else f"{bad} differences")
    return bad



def cmd_trace_checkpoint(args):
    """Lesson 7's figure, drawn by the same widget as lesson 6's: the WAL
    pages the steps wrote on, the newest record's fields, and the two heap
    pages with their pd_lsn and, once written, their checksums."""
    from .checksum import pg_checksum_page
    from .wal import XLOG_BLCKSZ, lsn_text, next_start, page_lsn, read_record
    with open(args.fixture) as f:
        fixture = json.load(f)
    seg = fixture["seg_size"]
    states, frames = [], []
    with tempfile.TemporaryDirectory() as d:
        changed = set()     # pages changed since the redo point, so dirty

        def heap(tabs, written=False):
            out = []
            for name, blk in (("ledger", fixture["last"]), ("hints", 0)):
                page = tabs[name].read_page(blk).data
                e = {"name": name, "block": blk, "lsn": lsn_text(page_lsn(page)),
                     "tuples": (int.from_bytes(page[12:14], "little") - 24) // 4,
                     "state": "written" if written else
                              "dirty" if name in changed else "clean"}
                if written:
                    e["checksum"] = signed16(int.from_bytes(page[8:10], "little"))
                    e["checksum_ok"] = (int.from_bytes(page[8:10], "little")
                                        == pg_checksum_page(page, blk))
                out.append(e)
            return out

        def step(kind, info):
            wal = info["wal"]
            changed.add({"insert": "ledger", "hint": "hints"}.get(kind))
            states.append((kind, dict(info), len(wal.records), wal.flushed,
                           heap(info["tables"], kind == "checkpoint")))
        wal, pool, tabs = replay_checkpoint(fixture, d, step)
    recs = wal.records
    addrs = sorted({a - a % XLOG_BLCKSZ for start, end, _ in recs
                    for a in range(start, end + XLOG_BLCKSZ, XLOG_BLCKSZ) if a < end})
    base = addrs[0]
    assert len(addrs) <= 4, "the figure draws at most four WAL pages"
    labels = ["row 61 (image)", "row 62", "commit", "hint (image)", "REDO", "running xacts",
              "CHECKPOINT"]
    kinds = ["ours", "ours", "commit", "ours", "ours", "other", "ours"]
    gaps = []
    for (s0, e0, _), (s1, e1, _) in zip(recs, recs[1:]):
        if next_start(e0, seg) < s1:
            gaps.append({"start": next_start(e0, seg) - base, "end": s1 - base,
                         "label": "other", "kind": "other"})
    redo = lsn_text(fixture["redo"])

    def frame(caption, upto, flushed, heapinfo):
        rs = [{"start": s0 - base, "end": e0 - base, "label": labels[i], "kind": kinds[i]}
              for i, (s0, e0, _) in enumerate(recs[:upto])]
        rs = [g for g in gaps if g["end"] <= rs[-1]["start"]] + rs
        start, end, rec = recs[upto - 1]
        r = read_record(lambda pos, n: wal.read(pos, pos + n), start, seg)
        fields = record_fields(r)
        for b in r.blocks:
            if b["image"]:
                im = b["image"]
                fields.append([f"image {b['id']}", f"{im['length']} bytes; hole at"
                               f" {im['hole_offset']}, {8192 - im['length']} bytes long;"
                               f" bimg_info 0x{im['bimg_info']:02X}"])
        pages = [{"addr": lsn_text(a), "off": a - base, "hdr": 40 if a % seg == 0 else 24,
                  "rem": int.from_bytes(wal.pages[a][16:20], "little")} for a in addrs]
        frames.append({"caption": caption, "pages": pages, "records": rs,
                       "current": len(rs) - 1, "insert": next_start(end, seg) - base,
                       "flushed": max(flushed - base, 0), "heap": heapinfo,
                       "fields": fields, "pg": {"same": True}})
    ins = [x for x in states if x[0] == "insert"]
    r0 = recs[0]
    frames_spec = [
        (f"Row 61 goes to ledger block {fixture['last']}, its first change since the checkpoint"
         f" whose redo point is {redo}: the page's pd_lsn is older than that, so the record"
         f" carries an image of the whole page, the new row on it, without the empty hole"
         f" between pd_lower and pd_upper. The row's own data is left out: the image has it."
         f" {int.from_bytes(r0[2][:4], 'little')} bytes in all.", ins[0]),
        (f"Row 62, a short one, goes to the same page. Its pd_lsn is now past the redo point,"
         f" so this record is an ordinary one:"
         f" {int.from_bytes(recs[1][2][:4], 'little')} bytes.", ins[1]),
        ("COMMIT, and the log is flushed to the end of the commit record.",
         next(x for x in states if x[0] == "commit")),
        ("A scan of hints finds its rows' inserting transaction committed and sets"
         " HEAP_XMIN_COMMITTED on each. That is the page's first change since the redo point,"
         " so with checksums on, MarkBufferDirtyHint() marks the buffer dirty and logs the"
         " whole page: FPI_FOR_HINT, a record a SELECT wrote. The page's pd_lsn becomes its"
         " end.",
         next(x for x in states if x[0] == "hint")),
    ]
    for caption, st in frames_spec:
        kind, info, upto, flushed, hp = st
        frame(caption, upto, flushed, hp)
    kind, info, upto, flushed_end, hp_written = next(x for x in states if x[0] == "checkpoint")
    hint_state = next(x for x in states if x[0] == "hint")
    redo_start = recs[4][0]
    frame(f"CHECKPOINT. First a CHECKPOINT_REDO record; where it starts, {lsn_text(redo_start)},"
          f" is the new redo point. From now on the first change to any page logs an image"
          f" again.", 5, hint_state[3], hint_state[4])
    lsns = [page_lsn(tabs[n].read_page(b).data) for n, b in (("ledger", fixture["last"]),
                                                              ("hints", 0))]
    frame("BufferSync() writes every buffer that was dirty: ledger's page, then hints' page,"
          " sorted by relation and block. Each write first flushes the log to the page's LSN,"
          " and sets pd_checksum in the buffer as the page goes out.", 5,
          max([hint_state[3]] + lsns), hp_written)
    frame("The running transactions, logged for standbys (copied here from the server), then"
          " the CHECKPOINT_ONLINE record, which holds the redo point, and a flush. pg_control"
          f" now says: latest checkpoint at {lsn_text(recs[6][0])}, redo at"
          f" {lsn_text(redo_start)}.", 7, flushed_end, hp_written)
    print(json.dumps({"frames": frames}, indent=1))


def cmd_trace_wal(args):
    """Lesson 6's figure: the WAL pages and the two heap pages after each
    step of replay_wal(), as JSON."""
    from .wal import XLOG_BLCKSZ, lsn_text, read_record
    with open(args.fixture) as f:
        fixture = json.load(f)
    theirs = server_records(fixture)
    f2 = fixture["flush"]
    theirs.append(read_record(fixture_wal_reader(fixture, "flush"), f2["start"],
                              fixture["seg_size"]))
    base = fixture["start"] - fixture["start"] % XLOG_BLCKSZ
    last = f2["end"] - 1
    npages = last // XLOG_BLCKSZ - base // XLOG_BLCKSZ + 1
    assert npages <= 4, "the figure draws at most four WAL pages"
    frames = []
    labels = {}

    def heap(table, pool, written=()):
        out = []
        for b in range(table.nblocks()):
            tag = next((t for t in pool.table if t.block == b), None)
            if tag is None and b not in written:
                continue
            page = table.read_page(b)
            out.append({"block": b, "lsn": lsn_text(page.header().lsn),
                        "tuples": page.max_offset(),
                        "state": "written" if b in written else "dirty"})
        return out

    def frame(caption, wal, current, table, pool, written=()):
        recs = []
        for i, (start, end, rec) in enumerate(wal.records):
            kind = "commit" if rec[17] == 1 else "ours"
            recs.append({"start": start - base, "end": end - base, "label": labels[i],
                         "kind": kind})
        others = [{"start": 40 if base % fixture["seg_size"] == 0 else 24,
                   "end": fixture["start"] - base, "label": "earlier", "kind": "other"}]
        if len(wal.records) > len(fixture["rows"]) + 1 and f2["start"] > fixture["end"]:
            from .wal import next_start
            gap0 = next_start(fixture["end"], fixture["seg_size"])
            if f2["start"] > gap0:
                others.append({"start": gap0 - base, "end": f2["start"] - base,
                               "label": "other", "kind": "other"})
        pages = []
        for k in range(npages):
            addr = base + k * XLOG_BLCKSZ
            pg = wal.pages.get(addr)  # noqa
            pages.append({"addr": lsn_text(addr), "hdr": 40 if addr % fixture["seg_size"] == 0
                          else 24, "rem": int.from_bytes(pg[16:20], "little") if pg else 0})
        start, end, rec = wal.records[current]
        r = read_record(lambda pos, n: wal.read(pos, pos + n), start, fixture["seg_size"])
        same = rec == theirs[current].raw
        frames.append({"caption": caption, "pages": pages, "records": others + recs,
                       "current": len(others) + current, "insert": wal.insert_lsn - base,
                       "flushed": max(wal.flushed - base, 0), "heap": heap(table, pool, written),
                       "fields": record_fields(r), "pg": {"same": same}})

    def step(kind, info):
        wal, table, pool = info["wal"], info["table"], info["pool"]
        n = len(wal.records) - 1
        start, end, rec = wal.records[-1]
        r = read_record(lambda pos, k: wal.read(pos, pos + k), start, fixture["seg_size"])
        if kind == "insert":
            labels[n] = f"row {info['n'] + 1}"
            b, o = info["tid"]
            init = r.info & 0x80
            text = (f"Row {info['n'] + 1} goes to block {b}, offset {o}"
                    + (", the first row of a new page, so the record is INSERT+INIT: redo"
                       " can build the page from nothing" if init else "")
                    + f". Its record is {len(rec)} bytes at {lsn_text(start)}, and its xl_prev"
                    f" is {lsn_text(r.prev)}, where the record before it starts. Block {b}'s"
                    f" pd_lsn becomes {lsn_text(end)}, the end of the record.")
            if r.pages_crossed:
                nxt = (start // XLOG_BLCKSZ + 1) * XLOG_BLCKSZ
                rem = int.from_bytes(wal.pages[nxt][16:20], "little")
                text += (f" It doesn't fit on its WAL page: the rest follows the next page's"
                         f" header, whose xlp_rem_len says {rem} bytes of it are left.")
            frame(text, wal, n, table, pool)
        elif kind == "commit":
            labels[n] = "commit"
            frame(f"COMMIT writes a {len(rec)}-byte Transaction record holding the commit"
                  f" time, at {lsn_text(start)}, and waits until the log is flushed up to its"
                  f" end, {lsn_text(end)}. The heap page is still only in shared"
                  f" buffers, dirty, and its pd_lsn hasn't moved: the commit didn't change it.", wal, n, table, pool)
        elif kind == "insert2":
            labels[n] = f"row {f2['row'][0]}"
            b, o = info["tid"]
            frame(f"A second transaction inserts row {f2['row'][0]}, a short one, into block {b}, offset {o}: a"
                  f" {len(rec)}-byte record at {lsn_text(start)}. Block {b}'s pd_lsn becomes"
                  f" {lsn_text(end)}, but the log is flushed only to"
                  f" {lsn_text(f2['flush_before'])}, as the server's was at that moment.",
                  wal, n, table, pool)
        elif kind == "evict":
            frame(f"pg_buffercache_evict() writes block {f2['block']} out. FlushBuffer() first flushes the"
                  f" log at least to the page's LSN, {lsn_text(f2['page_lsn'])} (the server"
                  f" flushed to {lsn_text(f2['flush_after'])}); only then is the page written,"
                  f" holding a row whose transaction has not committed.",
                  wal, len(wal.records) - 1, table, pool, written=(f2["block"],))

    with tempfile.TemporaryDirectory() as d:
        replay_wal(fixture, d, step)
    print(json.dumps({"frames": frames}, indent=1))



# ---- lesson 7: checkpoints, full-page writes, checksums ----

def signed16(v):
    """pageinspect shows checksums as smallint."""
    return v - 65536 if v >= 32768 else v


def cmd_checksums(args):
    """pg_checksum_page() over the file pages in lesson 7's fixture."""
    from .checksum import pg_checksum_page
    with open(args.fixture) as f:
        fixture = json.load(f)
    bad = 0
    for rel, pages in fixture["before"].items():
        for b, h in enumerate(pages):
            page = bytes.fromhex(h)
            stored = int.from_bytes(page[8:10], "little")
            mine = pg_checksum_page(page, b)
            bad += stored != mine
            print(f"{rel} block {b}: pd_checksum in the file {signed16(stored):6}"
                  f" (0x{stored:04X}), tinypg's pg_checksum_page() {signed16(mine):6}"
                  f" (0x{mine:04X})")
    print("every checksum the same" if not bad else f"{bad} different")
    if bad:
        raise SystemExit(1)


def records_in(fixture, key):
    """The records the recorder read from the server for one step."""
    from .wal import next_start, read_record
    f, seg = fixture[key], fixture["seg_size"]
    get, recs, pos = fixture_wal_reader(fixture, key), [], f["start"]
    while pos < f["end"]:
        r = read_record(get, pos, seg)
        recs.append(r)
        pos = next_start(r.end, seg)
    return recs


def replay_checkpoint(fixture, d, step=None):
    """Lesson 7's fixture: the two tables' files as they were after the
    first checkpoint, a pool with checksums on, and a WAL whose redo point
    is that checkpoint's; then the transaction (its first insert logs the
    page whole), the scan that sets hint bits, and the second checkpoint,
    each placed where the server's log had it. step(kind, info) is called
    after each record and after the buffers are written."""
    import struct
    from .bufmgr import FileSmgr, RelFileLocator, SharedBuffers
    from .checkpoint import CheckPoint, create_checkpoint
    from .wal import WAL, log_commit
    pool = SharedBuffers(16, FileSmgr(), data_checksums=True)
    f = fixture["fpw"]
    wal = WAL(f["start"], f["prev"], fixture["tli"], fixture["sysid"], fixture["seg_size"])
    wal.redo_lsn = fixture["redo"]
    pool.wal = wal
    tabs = {}
    for name in ("ledger", "hints"):
        path = os.path.join(d, name)
        with open(path, "wb") as fh:
            fh.write(b"".join(bytes.fromhex(h) for h in fixture["before"][name]))
        tabs[name] = HeapFile(path, fixture["columns"][name], pool=pool,
                              locator=RelFileLocator(*fixture["locators"][name]), wal=wal)
    info = {"wal": wal, "pool": pool, "tables": tabs}
    for cid, row in enumerate(f["rows"]):         # one INSERT statement each
        tid = tabs["ledger"].insert(row, f["xid"], cid=cid)
        step and step("insert", dict(info, tid=tid, row=row))
    commit_time, = struct.unpack("<q", records_in(fixture, "fpw")[-1].main)
    log_commit(wal, f["xid"], commit_time)
    step and step("commit", info)
    h = fixture["hint"]
    wal.insert_lsn, wal.prev_lsn = h["start"], h["prev"]
    n = tabs["hints"].set_xmin_committed(0)
    step and step("hint", dict(info, n=n))
    c = fixture["checkpoint"]
    wal.insert_lsn, wal.prev_lsn = c["start"], c["prev"]
    theirs = records_in(fixture, "checkpoint")
    counters = CheckPoint.unpack(theirs[-1].main)
    others = [r.raw for r in theirs[1:-1]]
    redo, start, end, written = create_checkpoint(pool, wal, tabs["ledger"].backend, counters,
                                                  others)
    step and step("checkpoint", dict(info, redo=redo, start=start, end=end, written=written))
    return wal, pool, tabs


def compare_checkpoint_fixture(fixture):
    """Returns the number of differences."""
    from .checksum import pg_checksum_page
    from .wal import lsn_text, parse_lsn
    bad = 0
    with tempfile.TemporaryDirectory() as d:
        seen = {}

        def step(kind, info):
            if kind == "checkpoint":
                seen.update(info)
        wal, pool, tabs = replay_checkpoint(fixture, d, step)
        mine_after = {"ledger": tabs["ledger"].read_page(fixture["last"]).data,
                      "hints": tabs["hints"].read_page(0).data}
        with open(os.path.join(d, "ledger"), "rb") as fh:
            fh.seek(BLCKSZ * fixture["last"])
            mine_after["ledger"] = fh.read(BLCKSZ)
        with open(os.path.join(d, "hints"), "rb") as fh:
            mine_after["hints"] = fh.read(BLCKSZ)
    mine = {start: (end, rec) for start, end, rec in wal.records}
    print(f"tinypg's log continues the server's at each step; redo point of the first"
          f" checkpoint {lsn_text(fixture['redo'])}")
    for key, title in (("fpw", "the transaction"), ("hint", "the scan of hints"),
                       ("checkpoint", "the checkpoint")):
        print(title + ":")
        for r in records_in(fixture, key):
            m = mine.get(r.start)
            kind = record_kind(r)
            img = [b["image"] for b in r.blocks if b["image"]]
            note = (f", image {img[0]['length']} bytes (hole at {img[0]['hole_offset']})"
                    if img else "")
            if m is None or (key == "checkpoint" and r.rmid != 0):
                print(f"  {lsn_text(r.start)}  {kind:24} {r.tot_len:5} bytes{note}:"
                      f" another process's, copied from the server")
                continue
            same = m[1] == r.raw and m[0] == r.end
            bad += not same
            print(f"  {lsn_text(r.start)}  {kind:24} {r.tot_len:5} bytes{note}:"
                  f" {'the same' if same else 'DIFFERENT'}")
        f = fixture[key]
        ok = wal.read(f["start"], f["end"]) == bytes.fromhex(f["wal"])
        bad += not ok
        print(f"  all {f['end'] - f['start']} bytes from {lsn_text(f['start'])}:"
              f" {'the same' if ok else 'DIFFERENT'}")
    ctl = fixture["checkpoint"]["control"]
    for name, m, t in (("redo point", seen["redo"], parse_lsn(ctl["redo_lsn"])),
                       ("checkpoint record", seen["start"], parse_lsn(ctl["checkpoint_lsn"]))):
        bad += m != t
        print(f"{name}: tinypg {lsn_text(m)}, pg_control {lsn_text(t)}")
    print("buffers the checkpoint wrote: " + ", ".join(
        f"{'ledger' if t.rel == fixture['locators']['ledger'][2] else 'hints'} block {t.block}"
        for t in seen["written"]))
    for rel, blk in (("ledger", fixture["last"]), ("hints", 0)):
        theirs = bytes.fromhex(fixture["after"][rel])
        m = mine_after[rel]
        same = m == theirs
        bad += not same
        ck = int.from_bytes(m[8:10], "little")
        print(f"{rel} block {blk} in the file afterwards: pd_lsn"
              f" {lsn_text(int.from_bytes(m[0:4], 'little') << 32 | int.from_bytes(m[4:8], 'little'))},"
              f" pd_checksum {signed16(ck)}"
              f" ({'checks out' if ck == pg_checksum_page(m, blk) else 'WRONG'}); the whole page"
              f" {'the same as' if same else 'DIFFERENT from'} PostgreSQL's")
    print("every record and page the same" if not bad else f"{bad} differences")
    return bad


# ---- lesson 8: crash recovery ----

def replay_recovery(fixture, key, d, torn=False, on_step=None):
    """Lesson 8's fixture: one crash's pg_control, the table's file and the
    WAL from the redo point on, as the server left them; recovery runs
    through a pool with checksums on. torn: block 1 as the script tore it
    in a copy of the data directory (crash 2). Returns the Recovery, or
    raises what recovery raised."""
    from .bufmgr import FileSmgr, RelFileLocator, SharedBuffers
    from .recovery import recover
    c = fixture[key]
    data = bytearray.fromhex(c["file"])
    if torn:
        data[BLCKSZ:2 * BLCKSZ] = bytes.fromhex(c["torn"])
    path = os.path.join(d, "rel")
    with open(path, "wb") as f:
        f.write(data)
    pool = SharedBuffers(16, FileSmgr(), data_checksums=True)
    pool.smgr.register(RelFileLocator(*c["locator"]), path)
    wal, base = bytes.fromhex(c["wal"]), c["wal_start"]

    def get(pos, n):
        assert base <= pos and pos + n <= base + len(wal), "outside the recorded WAL"
        return wal[pos - base:pos - base + n]
    return recover(pool, bytes.fromhex(c["control"]), get, fixture["seg_size"], on_step)


def step_text(step, c):
    """One line of `recover`'s output for a replayed record."""
    from .recovery import DONE, NEEDS_REDO, NOTFOUND, RESTORED
    from .wal import lsn_text
    r = step.record
    head = f"  {lsn_text(r.start)}  {record_kind(r):22} xid {r.xid:<4}"
    if not step.blocks:
        return f"{head} {step.note}"
    parts = []
    for block, action, before, after in step.blocks:
        where = f"block {block['block']}"
        if action == RESTORED:
            parts.append(f"{where}: image restored, the file's page not read; pd_lsn now"
                         f" {lsn_text(after)}")
        elif action == NEEDS_REDO:
            parts.append(f"{where}: pd_lsn {lsn_text(before)} < record end {lsn_text(r.end)},"
                         f" so redo ({step.note}); pd_lsn now {lsn_text(after)}")
        elif action == DONE:
            parts.append(f"{where}: pd_lsn {lsn_text(before)} >= record end {lsn_text(r.end)},"
                         f" so already on the page: nothing done")
        elif action == NOTFOUND:
            parts.append(f"{where}: not in the file: nothing done")
    return f"{head} " + "; ".join(parts)


def cmd_recover(args):
    """Crash recovery over a crash recorded in lesson 8's fixture, compared
    with the pages PostgreSQL's own recovery wrote."""
    from .bufmgr import InvalidPage
    from .checksum import page_is_verified
    from .recovery import read_control
    from .wal import lsn_text
    with open(args.fixture) as f:
        fixture = json.load(f)
    c = fixture[args.crash]
    ctl = read_control(bytes.fromhex(c["control"]))
    print(f"pg_control: {ctl.state_name}; latest checkpoint at {lsn_text(ctl.checkpoint)},"
          f" its redo point {lsn_text(ctl.checkpoint_copy.redo)}; CRC"
          f" {'checks out' if ctl.crc_ok else 'WRONG'}")
    bad = 0
    runs = [(True, "the copy with block 1 torn"), (False, "the data directory itself")] \
        if "torn" in c else [(False, None)]
    for torn, title in runs:
        if title:
            print(f"\n{title}:")
        data = bytearray.fromhex(c["file"])
        if torn:
            data[BLCKSZ:2 * BLCKSZ] = bytes.fromhex(c["torn"])
        for b in range(len(data) // BLCKSZ):
            ok, computed, stored = page_is_verified(data[b * BLCKSZ:(b + 1) * BLCKSZ], b)
            print(f"block {b} in the file: pd_lsn {lsn_text(page_lsn_of(data, b))},"
                  + (" checksum checks out" if ok else
                     f" checksum fails (computed {computed}, stored {stored})"))
        print(f"redo starts at {lsn_text(ctl.checkpoint_copy.redo)}")
        with tempfile.TemporaryDirectory() as d:
            try:
                r = replay_recovery(fixture, args.crash, d, torn,
                                    lambda rec, step: print(step_text(step, c)))
            except InvalidPage as e:
                print(f"  {lsn_text(e.record.start)}  {record_kind(e.record):22} xid"
                      f" {e.record.xid:<4} FATAL: {e}")
                print("recovery fails; PostgreSQL's did too" if torn else "recovery fails")
                bad += not torn
                continue
            res = r.result
            print(f"end of the log: {res.why}")
            print(f"redo done at {lsn_text(res.last)}")
            print("the end-of-recovery checkpoint wrote: "
                  + (", ".join(f"block {t.block}" for t in res.written) or "nothing"))
            print("commit records for xids " + ", ".join(map(str, r.committed)))
            with open(os.path.join(d, "rel"), "rb") as f:
                mine = f.read()
        theirs = bytes.fromhex(c["after"])
        for b in range(len(theirs) // BLCKSZ):
            m, t = mine[b * BLCKSZ:(b + 1) * BLCKSZ], theirs[b * BLCKSZ:(b + 1) * BLCKSZ]
            same = m == t
            bad += not same
            print(f"block {b} afterwards: {'the same as' if same else 'DIFFERENT from'}"
                  f" PostgreSQL's after its recovery (pd_lsn {lsn_text(page_lsn_of(mine, b))},"
                  f" pd_checksum {signed16(int.from_bytes(m[8:10], 'little'))})")
    print("every page the same" if not bad else f"{bad} differences")
    if bad:
        raise SystemExit(1)


def cmd_trace_recovery(args):
    """Lesson 8's figure: both crashes replayed record by record. Each
    frame has the log from the redo point (records with what replay did to
    them so far), the table's block 1 as the crash left it in the file, and
    as it is in tinypg's buffer after the record."""
    from .checksum import page_is_verified
    from .page import LP_NORMAL
    from .recovery import NEEDS_REDO, RESTORED
    from .wal import lsn_text, page_lsn
    import struct
    with open(args.fixture) as f:
        fixture = json.load(f)
    cols = fixture["columns"]

    def tuples(page, old=None):
        out = []
        p = Page(page)
        for off in range(1, p.max_offset() + 1):
            lp = p.item_id(off)
            if lp.flags != LP_NORMAL:
                continue
            tup = p.get_item(off)
            h = read_header(tup)
            vals = deform_tuple(tup, cols)
            text = vals[1] if len(vals[1]) <= 16 else f"{vals[1][:4]}... ({len(vals[1])} chars)"
            e = {"lp": off, "xmin": h["xmin"], "cid": h["cid"], "row": f"{vals[0]}, '{text}'"}
            if old is not None and (off > len(old) or old[off - 1] != (h["xmin"], h["cid"])):
                e["c"] = "new"
            out.append(e)
        return out

    def keys(page):
        p = Page(page)
        return [(read_header(p.get_item(o))["xmin"], read_header(p.get_item(o))["cid"])
                for o in range(1, p.max_offset() + 1)]

    labels = {"CHECKPOINT_REDO": "REDO", "RUNNING_XACTS": "xacts", "CHECKPOINT_ONLINE": "CKPT",
              "COMMIT": "commit"}
    frames = []
    for key, torn_title in (("crash1", "crash 1, full_page_writes on"),
                            ("crash2", "crash 2, full_page_writes off")):
        c = fixture[key]
        data = bytes.fromhex(c["file"])
        filepage = data[BLCKSZ:2 * BLCKSZ]
        ok, computed, stored = page_is_verified(filepage, 1)
        file_panel = {"lsn": lsn_text(page_lsn(filepage)), "ok": ok,
                      "tuples": tuples(filepage) if ok else None}
        steps = []
        with tempfile.TemporaryDirectory() as d:
            def on_step(r, step):
                buf = r.pool.table.get(next((t for t in r.pool.table if t.block == 1), None))
                page = bytes(r.pool.blocks[buf]) if buf is not None else None
                steps.append((step, page))
            r = replay_recovery(fixture, key, d, False, on_step)
            with open(os.path.join(d, "rel"), "rb") as fh:
                written = fh.read()[BLCKSZ:2 * BLCKSZ]
        recs = []
        for step, _ in steps:
            rec = step.record
            kind = record_kind(rec).split()[-1]
            label = "insert" if rec.rmid == 10 else labels.get(kind, kind)
            recs.append({"lsn": lsn_text(rec.start), "label": label,
                         "kind": "commit" if kind == "COMMIT" else
                                 "ours" if rec.rmid == 10 else "other"})
        # label inserts with the row they insert, read from the replayed page
        last_page = steps[-1][1]
        for (step, _), rr in zip(steps, recs):
            if step.record.rmid == 10:
                off = struct.unpack_from("<H", step.record.main)[0]
                vals = deform_tuple(Page(last_page).get_item(off), cols)
                rr["label"] = f"row {vals[0]}"
        end = {"lsn": lsn_text(r.result.end), "why": r.result.why}
        frames.append({"caption": (
            f"{torn_title.capitalize()}. pg_control says the last checkpoint's redo point is"
            f" {lsn_text(r.result.redo)}, so replay starts there. Block 1 of the table, in the file"
            f" as the crash left it: " + (
                f"torn, as the script made it: its checksum fails (computed {computed}, stored"
                f" {stored})." if not ok else
                f"written by the eviction, pd_lsn {file_panel['lsn']}; its checksum checks out.")),
            "crash": torn_title, "records": recs, "current": -1, "done": 0, "end": end,
            "file": file_panel, "buffer": None, "decision": ""})
        prev_keys = None
        for i, (step, page) in enumerate(steps):
            rec = step.record
            rs = [dict(x) for x in recs]
            for j in range(i + 1):
                st = steps[j][0]
                rs[j]["action"] = (st.blocks[0][1] if st.blocks else "none")
            buf = None
            if page is not None:
                buf = {"lsn": lsn_text(page_lsn(page)), "tuples": tuples(page, prev_keys)}
                prev_keys = keys(page)
            if step.blocks:
                _, action, before, after = step.blocks[0]
                if action == RESTORED:
                    dec = (f"The record carries an image of block 1. It is restored whatever the"
                           f" file holds, without reading it, and pd_lsn set to the record's end,"
                           f" {lsn_text(after)}.")
                elif action == NEEDS_REDO:
                    dec = (f"pd_lsn {lsn_text(before)} is older than the record's end"
                           f" {lsn_text(rec.end)}: the change is applied ({step.note}), with"
                           f" t_cid {FIRST_CID} and t_xmin {rec.xid}; pd_lsn becomes"
                           f" {lsn_text(after)}.")
                else:
                    dec = (f"pd_lsn {lsn_text(before)} is not older than the record's end"
                           f" {lsn_text(rec.end)}: the page already has this change; nothing"
                           f" is done.")
            else:
                dec = step.note[0].upper() + step.note[1:] + "."
            frames.append({"caption": f"{record_kind(rec)} at {lsn_text(rec.start)}"
                           + (f", xid {rec.xid}" if rec.xid else "") + ". " + dec,
                           "crash": torn_title, "records": rs, "current": i, "done": i + 1,
                           "end": end, "file": file_panel, "buffer": buf, "decision": ""})
        same = written == bytes.fromhex(c["after"])[BLCKSZ:2 * BLCKSZ]
        ok_w = page_is_verified(written, 1)[0]
        rs = [dict(x, action=(st.blocks[0][1] if st.blocks else "none"))
              for x, (st, _) in zip(recs, steps)]
        frames.append({"caption": (
            f"At {end['lsn']} there is no next record: {end['why']}. Redo is done at"
            f" {lsn_text(r.result.last)}. The end-of-recovery checkpoint writes block 1 to the file"
            f" with a new checksum" + (": the same 8192 bytes as PostgreSQL's recovery wrote."
                                       if same else ", DIFFERENT from what PostgreSQL's"
                                       " recovery wrote.")),
            "crash": torn_title, "records": rs, "current": len(recs), "done": len(recs),
            "end": end, "file": {"lsn": lsn_text(page_lsn(written)), "ok": ok_w,
                                 "tuples": tuples(written), "written": True},
            "buffer": {"lsn": lsn_text(page_lsn(steps[-1][1])), "tuples": tuples(steps[-1][1])},
            "decision": ""})
    print(json.dumps({"frames": frames}, indent=1))


FIRST_CID = 0


def page_lsn_of(data, b):
    from .wal import page_lsn
    return page_lsn(data[b * BLCKSZ:(b + 1) * BLCKSZ])


def cmd_compare(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    if "checkpoint" in fixture:
        if compare_checkpoint_fixture(fixture):
            raise SystemExit(1)
        return
    if "flush" in fixture and "wal" in fixture:
        if compare_wal_fixture(fixture):
            raise SystemExit(1)
        return
    if "nbuffers" in fixture:
        if compare_buffers_fixture(fixture):
            raise SystemExit(1)
        return
    if "bulk" in fixture:
        with tempfile.TemporaryDirectory() as d:
            compare_fsm_fixture(fixture, d)
        return
    for name, tf in fixture_tables(fixture):
        if args.table and name not in args.table.split(","):
            continue
        rows = sum(len(i["rows"]) for i in tf["inserts"])
        cols = ", ".join(f"{a.name} {a.type.name}"
                         + (" STORAGE PLAIN" if a.storage != a.type.storage == "x" else "")
                         for a in make_desc(tf.get("columns") or tf["types"]))
        head = f"{name} ({cols}): " if "tables" in fixture else ""
        with tempfile.TemporaryDirectory() as d:
            try:
                table = replay(tf, os.path.join(d, "t"))
            except NotImplementedError as e:
                print(f"{head}{len(tf['inserts'])} INSERTs, {rows} rows; tinypg cannot"
                      f" write them ({e}), so it reads PostgreSQL's pages instead")
                read_back(tf, d)
                continue
            mine = [table.read_page(b) for b in range(table.nblocks())]
            tmine = ([table.toast.heap.read_page(b) for b in range(table.toast.heap.nblocks())]
                     if table.toast else [])
        theirs = [Page(bytes.fromhex(h)) for h in tf["pages"]]
        print(f"{head}{len(tf['inserts'])} INSERTs, {rows} rows; PostgreSQL wrote"
              f" {len(theirs)} pages, tinypg {len(mine)}")
        compare_pages(theirs, mine)
        if table.toast:
            ttheirs = [Page(bytes.fromhex(h)) for h in tf["toast"]["pages"]]
            print(f"  its TOAST relation: PostgreSQL wrote {len(ttheirs)} pages,"
                  f" tinypg {len(tmine)}")
            compare_pages(ttheirs, tmine, "  toast block")


def read_back(tf, d):
    """Decode a recorded table's pages, TOAST relation included, and check
    every row against the values that were inserted."""
    def write(path, pages):
        with open(path, "wb") as f:
            f.write(b"".join(bytes.fromhex(h) for h in pages))
        return path
    toast = ToastRel(HeapFile(write(os.path.join(d, "pg_toast"), tf["toast"]["pages"]),
                              TOAST_DESC), None, None)
    table = HeapFile(write(os.path.join(d, "pg"), tf["pages"]), tf["columns"], toast)
    expected = [[coerce(a.type.name, fixture_value(v)) for a, v in zip(table.desc, row)]
                for ins in tf["inserts"] for row in ins["rows"]]
    got = [values for _, _, values in table.scan()]
    for row, (tid, _, datums) in zip(got, table.scan_datums()):
        forms = ", ".join(f"{a.name} {datum_form(dt)}" for a, dt in zip(table.desc, datums)
                          if a.type.len == -1)
        print(f"  {tid}: {row_text(row)}; {forms}")
    same = sum(g == e for g, e in zip(got, expected))
    print(f"  {same} of {len(expected)} rows read back equal to the values inserted")


def datum_form(datum):
    """How a stored column is held, in words."""
    if datum is None:
        return "NULL"
    if len(datum) and varatt.is_external(datum):
        rawsize, extinfo, valueid, _ = varatt.toast_pointer(datum)
        how = ("compressed" if (extinfo & varatt.VARLENA_EXTSIZE_MASK) < rawsize - varatt.VARHDRSZ
               else "uncompressed")
        return f"is a TOAST pointer to value {valueid} ({how})"
    if len(datum) > 4 and varatt.is_4b_c(datum):
        _, method, stored = varatt.compressed_parts(datum)
        return f"is {'pglz' if method == 0 else 'lz4'}-compressed inline ({len(stored)} bytes)"
    return f"is inline ({len(datum)} bytes)"


def layout_frames(name, desc, row, pg_len):
    """Frames for one row: the header, then one frame per column as
    fill_val() places it, with the padding in front of it."""
    data, bitmap, infomask, placed = fill_tuple(to_datums(row, desc), desc)
    hoff = maxalign(SIZEOF_HEAP_TUPLE_HEADER + len(bitmap or b""))
    cols = ", ".join(f"{a.name} {a.type.name}" for a in desc)
    title = f"{name} ({cols}): {row_text(row)}"
    segs = [{"lo": 0, "hi": SIZEOF_HEAP_TUPLE_HEADER, "kind": "header", "label": "header"}]
    if bitmap:
        segs.append({"lo": SIZEOF_HEAP_TUPLE_HEADER,
                     "hi": SIZEOF_HEAP_TUPLE_HEADER + len(bitmap), "kind": "bitmap",
                     "label": "nulls " + "".join("1" if v is not None else "0" for v in row)})
    if segs[-1]["hi"] < hoff:
        segs.append({"lo": segs[-1]["hi"], "hi": hoff, "kind": "pad", "label": "pad"})
    frames = [{"title": title, "segments": [dict(s) for s in segs], "len": hoff,
               "on": None, "pg": None,
               "caption": (f"{title}. The 23-byte header"
                           + (f", a {len(bitmap)}-byte null bitmap" if bitmap else "")
                           + f"; t_hoff = MAXALIGN({SIZEOF_HEAP_TUPLE_HEADER}"
                           + (f" + {len(bitmap)}" if bitmap else "")
                           + f") = {hoff}, so the data starts at byte {hoff}.")}]
    for att, value, p in zip(desc, row, placed):
        if p is None:
            frames.append({"title": title, "segments": [dict(s) for s in segs],
                           "len": segs[-1]["hi"], "on": None, "pg": None,
                           "caption": f"{att.name} {att.type.name} is NULL: a 0 bit"
                                      f" in the bitmap and no bytes at all."})
            continue
        pad_from, start, end, form = (x + hoff if isinstance(x, int) else x for x in p)
        if start > pad_from:
            segs.append({"lo": pad_from, "hi": start, "kind": "pad", "label": "pad"})
        segs.append({"lo": start, "hi": end, "kind": "col", "label": att.name,
                     "sub": f"{att.type.name} {end - start} B"})
        why = {"fixed": f"typalign {att.type.align}: starts at a multiple of"
                        f" {ALIGN[att.type.align]}",
               "1b-converted": "short varlena: a 1-byte header, no alignment",
               "1b": "short varlena: a 1-byte header, no alignment",
               "4b": f"4-byte varlena header, aligned to {ALIGN[att.type.align]}"}[form]
        padding = f", after {start - pad_from} bytes of padding" if start > pad_from else ""
        where = f"byte {start}" if end - start == 1 else f"bytes {start}-{end - 1}"
        frames.append({"title": title, "segments": [dict(s) for s in segs], "len": end,
                       "on": len(segs) - 1, "pg": None,
                       "caption": f"{att.name} {att.type.name} = {literal(value)}:"
                                  f" {where} ({why}){padding}."})
    total = hoff + len(data)
    frames[-1]["pg"] = {"lp_len": pg_len, "tinypg": total}
    frames[-1]["caption"] += (f" The tuple is {total} bytes; on the page it takes"
                              f" MAXALIGN({total}) = {maxalign(total)}.")
    return frames


def cmd_trace_layout(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    frames = []
    for spec in args.rows:
        name, _, n = spec.partition(":")
        tf = fixture["tables"][name]
        desc = make_desc(tf["columns"])
        row = [r for ins in tf["inserts"] for r in ins["rows"]][int(n or 1) - 1]
        row = [coerce(a.type.name, v) for a, v in zip(desc, row)]
        page = Page(bytes.fromhex(tf["pages"][0]))
        pg_len = page.item_id(int(n or 1)).len
        frames += layout_frames(name, desc, row, pg_len)
    head = {"source": "python3 -m tinypg trace-layout " + args.fixture + " " + " ".join(args.rows),
            "maxlen": max(f["len"] for f in frames)}
    print(json.dumps(head)[:-1] + ', "frames": [')
    print(",\n".join(json.dumps(f) for f in frames))
    print("]}")


def toast_frames(name, tf, n):
    """Frames for row n of a recorded table: each step the toaster takes."""
    from .toast import TOAST_MAX_CHUNK_SIZE, TOAST_TUPLE_THRESHOLD
    frames, chunks = [], []
    toastname = tf["toast"]["name"]
    desc = make_desc(tf["columns"])
    row = [r for ins in tf["inserts"] for r in ins["rows"]][n - 1]
    row = [coerce(a.type.name, fixture_value(v)) for a, v in zip(desc, row)]
    title = f"{name}: {row_text(row)}"

    def attrs(datums):
        out = []
        for att, value, d in zip(desc, row, datums):
            a = {"name": att.name, "size": len(d), "form": "fixed"}
            if att.type.len == -1:
                a["raw"] = len(value.encode()) + varatt.VARHDRSZ
                a["form"] = ("external" if varatt.is_external(d) else "compressed"
                             if varatt.is_4b_c(d) else "plain")
            out.append(a)
        return out

    def on_step(event, i, datums, data_size, max_data):
        hoff = maxalign(SIZEOF_HEAP_TUPLE_HEADER)
        new = []
        length = hoff + data_size
        a = attrs(datums)
        att = desc[i].name if i is not None else None
        fits = "under" if length <= TOAST_TUPLE_THRESHOLD else "still over"
        if event == "start":
            cap = (f"{title}. Formed as is, the tuple would be {length} bytes, more"
                   f" than TOAST_TUPLE_THRESHOLD ({TOAST_TUPLE_THRESHOLD}). The toaster"
                   f" must bring its data down to {max_data} bytes or less: the target,"
                   f" {TOAST_TUPLE_THRESHOLD}, less the {hoff}-byte header.")
        elif event == "compressed":
            cap = (f"The biggest value, {att} ({a[i]['raw']} bytes with its header),"
                   f" compresses with pglz to"
                   f" {a[i]['size']} bytes, 8 of them header. The tuple is now {length}"
                   f" bytes, {fits} the target.")
        elif event == "incompressible":
            cap = (f"pglz cannot shrink {att} ({a[i]['size']} bytes) enough: it stays as it"
                   f" is, marked incompressible. The tuple is {fits} the target.")
        else:
            rawsize, extinfo, valueid, _ = varatt.toast_pointer(datums[i])
            stored = extinfo & varatt.VARLENA_EXTSIZE_MASK
            new = [{"id": valueid, "seq": k, "len": min(TOAST_MAX_CHUNK_SIZE,
                                                       stored - k * TOAST_MAX_CHUNK_SIZE)}
                   for k in range(-(-stored // TOAST_MAX_CHUNK_SIZE))]
            chunks.extend(new)
            what = "its compressed bytes" if stored < rawsize - varatt.VARHDRSZ else "its bytes"
            why = {"external-at-once": f"{att} is still bigger than {max_data} bytes on its"
                                       f" own, so it moves out of line at once",
                   "external": f"Nothing is left to compress, so the biggest value still"
                               f" inline, {att}, moves out of line",
                   "external-main": f"{att} (STORAGE MAIN) moves out of line"}[event]
            cap = (f"{why}: {what} ({stored} bytes) go into {toastname} as"
                   f" {len(new)} chunk{'s' if len(new) > 1 else ''} of at most"
                   f" {TOAST_MAX_CHUNK_SIZE} bytes, chunk_id {valueid}. The tuple keeps an"
                   f" 18-byte TOAST pointer and is now {length} bytes.")
        frames.append({"title": title, "event": event, "on": i, "attrs": a, "len": length,
                       "threshold": TOAST_TUPLE_THRESHOLD,
                       "chunks": [dict(c, new=c in new) for c in chunks],
                       "toast": toastname, "pg": None, "caption": cap})

    with tempfile.TemporaryDirectory() as d:
        table = replay(tf, os.path.join(d, "t"), trace_row=(n, on_step))
        tid = [t for t, _, _ in table.scan()][n - 1]
        mine = table.read_page(tid[0]).item_id(tid[1]).len
    theirs = Page(bytes.fromhex(tf["pages"][tid[0]])).item_id(tid[1]).len
    frames[-1]["pg"] = {"lp_len": theirs, "tinypg": mine}
    frames[-1]["caption"] += f" Stored: {mine} bytes; PostgreSQL 19.0's lp_len: {theirs}."
    return frames


def cmd_trace_toast(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    frames = []
    for spec in args.rows:
        name, _, n = spec.partition(":")
        frames += toast_frames(name, fixture["tables"][name], int(n or 1))
    head = {"source": "python3 -m tinypg trace-toast " + args.fixture + " " + " ".join(args.rows)}
    print(json.dumps(head)[:-1] + ', "frames": [')
    print(",\n".join(json.dumps(f) for f in frames))
    print("]}")


def fsm_frame(table, caption, path=None, chosen=None, pg=None):
    """The state the pg-fsm figure draws: the bottom FSM page's tree over
    heap pages 0-7, slot 0 of the two pages above it, every fp_next_slot,
    and the free space each heap page really has."""
    from .fsm import NON_LEAF_NODES_PER_PAGE, FSM_ROOT_LEVEL
    fsm = table.fsm
    pages = []
    for blk in range(fsm.nblocks()):
        fp = fsm.peek(blk)
        pages.append({"block": blk, "level": FSM_ROOT_LEVEL - blk,
                      "init": fp.page.header().upper != 0, "next": fp.next_slot,
                      "slot0": fp.get_avail(0), "top": fp.node(0)})
    nodes = {}
    if fsm.nblocks() >= 3:
        bottom = fsm.peek(2)
        for n in (0, 511, 1023, 1024, *range(2047, 2051), *range(4095, 4103)):
            nodes[n] = bottom.node(n)
    heap = [table.read_page(b).heap_free_space() for b in range(table.nblocks())]
    return {"caption": caption, "pages": pages, "nodes": nodes, "heap": heap,
            "path": path or [], "chosen": chosen, "leaf0": NON_LEAF_NODES_PER_PAGE, "pg": pg}


def cmd_trace_fsm(args):
    """Frames for lesson 4's figure, from the recorded fixture."""
    from .fsm import avail_to_cat, needed_to_cat
    with open(args.fixture) as f:
        fixture = json.load(f)
    frames = []

    def step(event, table, info):
        if event == "row" and info["tid"] == (1, 1):
            free = table.read_page(0).heap_free_space()
            frames.append(fsm_frame(table, (
                f"Row {info['n']} of the INSERT does not fit in block 0, which has {free} bytes"
                f" left. The INSERT records that, category {free} / 32 ="
                f" {avail_to_cat(free)}, which creates the map: three pages, of which the"
                f" bottom one (block 2) and the root (block 0) are initialized when read."
                f" No page has category {needed_to_cat(232)} (232 bytes), so the table"
                f" grows to block 1.")))
        elif event == "row" and info["last"]:
            frames.append(fsm_frame(table, (
                f"After all {info['n']} rows: blocks 0-6 were each recorded as they"
                f" filled, with category 4. Block 7 was never recorded, and nothing above"
                f" the bottom page knows of any of them: block 1 of the map is still all"
                f" zeros.")))
        elif event == "vacuum":
            frames.append(fsm_frame(table, (
                "DELETE empties block 2 and half of block 5; VACUUM records the free space"
                " of every page (8164 bytes: category 255; 4084: 127; 2972: 92), then fills"
                " in the pages above and resets every fp_next_slot to 0.")))
        elif event == "single":
            bottom, tid = info["visits"][-1], info["tid"]
            if 0 in bottom["path"]:
                how = (f"starts at fp_next_slot {bottom['start']}, past block 7. Nothing to"
                       f" its right has room, so the climb wraps around to the root (node 0)"
                       f" and the way down, left first, leads to slot {bottom['slot']}.")
            else:
                how = (f"starts at fp_next_slot {bottom['start']}, climbs until a node has 8"
                       f" or more, and goes down, left first, to slot {bottom['slot']}.")
            frames.append(fsm_frame(table, (
                f"A new session inserts ({info['row'][0]}, ...), 232 bytes: category 8. Slot 0"
                f" of the root and middle pages leads down; the bottom page {how} The row"
                f" lands at ({tid[0]},{tid[1]}) and fp_next_slot becomes"
                f" {bottom['slot'] + 1}. The map still says what VACUUM saw."),
                path=bottom["path"], chosen=bottom["slot"],
                pg={"ctid": info["ins"]["ctid"], "tinypg": list(tid)}))

    with tempfile.TemporaryDirectory() as d:
        replay_fsm(fixture, d, step)
    head = {"source": f"python3 -m tinypg trace-fsm {args.fixture}"}
    print(json.dumps(head)[:-1] + ', "frames": [')
    print(",\n".join(json.dumps(f) for f in frames))
    print("]}")


def cmd_fsm(args):
    """Print an _fsm file's pages as pageinspect's fsm_page_contents() does:
    every non-zero node, then fp_next_slot."""
    from .fsm import FSMPage, FSM_ROOT_LEVEL, NODES_PER_PAGE, logical_to_physical
    with open(args.file, "rb") as f:
        raw = f.read()
    names = {logical_to_physical((level, 0)): f"level {level}"
             for level in range(FSM_ROOT_LEVEL + 1)}
    for blkno in range(len(raw) // BLCKSZ):
        fp = FSMPage(Page(raw[blkno * BLCKSZ:(blkno + 1) * BLCKSZ]))
        if fp.page.header().upper == 0:
            print(f"block {blkno} ({names.get(blkno, 'page')}): all zeros")
            continue
        nodes = [f"{n}: {fp.node(n)}" for n in range(NODES_PER_PAGE) if fp.node(n)]
        print(f"block {blkno} ({names.get(blkno, 'page')}): " + ", ".join(nodes)
              + f"; fp_next_slot: {fp.next_slot}")



def xact_fixture_get(part):
    """A get(pos, n) over one part of lesson 9's recorded WAL."""
    wal, base = bytes.fromhex(part["wal"]), part["wal_start"]

    def get(pos, n):
        assert base <= pos and pos + n <= base + len(wal), "outside the recorded WAL"
        return wal[pos - base:pos - base + n]
    return get


def cmd_clog(args):
    """Lesson 9: PostgreSQL's pg_xact/0000 as recorded at a checkpoint, the
    commit and abort records after it applied by tinypg, the result
    compared with the file at the part's last recorded checkpoint, and the
    recorded xids' two bits read from that file."""
    from .clog import STATUS_NAMES, Clog, place, replay
    from .wal import lsn_text
    with open(args.fixture) as f:
        fixture = json.load(f)
    part = fixture[args.part]
    before, after = bytes.fromhex(part["before"]), bytes.fromhex(part["after"])
    clog = Clog.from_segments({0: before})
    print(f"pg_xact/0000 at the checkpoint whose redo point is {lsn_text(part['redo'])}:"
          f" {len(before)} bytes, {len(before) // 8192} page{'s' * (len(before) > 8192)}")
    print(f"the commit log records from there to the last recorded checkpoint,"
          f" at {lsn_text(part['end'])}:")
    replay(clog, xact_fixture_get(part), part["redo"], part["end"], fixture["seg_size"],
           lambda rec, text: print(f"  {lsn_text(rec.start)}  {record_kind(rec):22} {text}"))
    mine = clog.segment(0)
    same = mine == after
    print(f"pg_xact/0000 afterwards: {len(mine)} bytes, "
          + ("the same as PostgreSQL's after its checkpoint" if same else
             f"DIFFERENT from PostgreSQL's ({len(after)} bytes)"))
    xids = part["xids"]
    xids = list(xids.values()) if isinstance(xids, dict) else xids
    server = Clog.from_segments({0: after})
    print("the xids, read from PostgreSQL's file:")
    print("    xid  page  byte  bits  value  status")
    for x in xids:
        pageno, byteno, shift = place(x)
        v = server.get(x)
        print(f"  {x:>5}  {pageno:>4}  {byteno:>4}  {shift}-{shift + 1}   {v:02b}     {STATUS_NAMES[v]}")
    return 0 if same else 1



def cmd_trace_xact(args):
    """Lesson 9's figure: the recorded sessions run through tinypg's
    Transaction from the recorded pg_xact/0000, statement by statement.
    Each frame has the next xid, the commit log bytes that hold the
    lesson's xids (each cell: xid, two bits, status, what took it) and the
    records the statement wrote; at each checkpoint the bytes are compared
    with PostgreSQL's file."""
    import struct
    from .checkpoint import CheckPoint
    from .clog import STATUS_NAMES, Clog, Transaction, XidGen, parse_xact
    from .wal import next_start, read_next_record
    with open(args.fixture) as f:
        fixture = json.load(f)
    seg = fixture["seg_size"]
    frames = []

    def first_next_xid(part):
        get = xact_fixture_get(part)
        rec = read_next_record(get, part["redo"], None, seg)
        while not (rec.rmid == 0 and rec.info == 0x10):
            rec = read_next_record(get, next_start(rec.end, seg), rec.start, seg)
        return CheckPoint.unpack(rec.main).next_xid

    class Run:
        def __init__(self, part, title, byte_range):
            self.part, self.title, self.byte_range = part, title, byte_range
            self.clog = Clog.from_segments({0: bytes.fromhex(part["before"])})
            self.clog.on_set = self.on_set
            self.changed, self.logged, self.who = set(), [], {}
            self.gen = XidGen(first_next_xid(part), self.clog, self.log)
            self.per_bit = None          # caption function while frames follow each bit

        def log(self, rmid, info, xid, main):
            if rmid == 1:
                status, subs = parse_xact(info, main)
                self.logged.append(f"Transaction {'COMMIT' if status == 1 else 'ABORT'} xid {xid}"
                                   + (f"; subxacts: {', '.join(map(str, subs))}" if subs else ""))
            else:
                self.logged.append(f"CLOG ZEROPAGE page {struct.unpack('<q', main)[0]}")

        def on_set(self, x, old, new):
            self.changed.add(x)
            if self.per_bit:
                self.frame(self.per_bit(x, old, new))

        def cells(self, compare):
            out = []
            for pageno, byteno in self.byte_range:
                if pageno not in self.clog.pages:
                    out.append({"page": pageno, "byte": byteno, "absent": True})
                    continue
                cs = []
                for k in range(4):
                    x = pageno * 32768 + byteno * 4 + k
                    v = self.clog.get(x)
                    c = {"xid": x, "bits": f"{v:02b}", "status": STATUS_NAMES[v],
                         "who": self.who.get(x, "")}
                    if x in self.changed:
                        c["c"] = "set"
                    cs.append(c)
                b = {"page": pageno, "byte": byteno, "cells": cs,
                     "value": f"{self.clog.pages[pageno][byteno]:08b}"}
                if compare:
                    data = bytes.fromhex(self.part[compare])
                    b["server"] = f"{data[pageno * 8192 + byteno]:08b}"
                    b["same"] = data == self.clog.segment(0)
                out.append(b)
            return out

        def frame(self, caption, compare=None):
            frames.append({"caption": caption, "title": self.title, "next": self.gen.next_xid,
                           "bytes": self.cells(compare), "records": self.logged})
            self.changed, self.logged = set(), []

        def write(self, t, who):
            x = t.write()
            self.who[x] = who
            return x

    r = Run(fixture["part1"], "pg_xact/0000, page 0, bytes 166 and 167", [(0, 166), (0, 167)])
    r.frame(f"pg_xact/0000 as PostgreSQL's CHECKPOINT wrote it. The next xid is {r.gen.next_xid};"
            " every xid from there on is 00 (in progress): nothing has finished them.")
    t = Transaction(r.gen, r.log)
    r.frame("BEGIN; SELECT count(*) FROM items. A transaction that has only read has no xid:"
            f" the next xid is still {r.gen.next_xid}.")
    x = r.write(t, "row 1")
    r.frame(f"INSERT: the transaction's first write takes xid {x} and the counter moves on."
            " Nothing is written to the commit log: 00 already says in progress.")
    t.commit()
    r.frame(f"COMMIT: a commit record, then xid {x}'s two bits become 01, committed.")
    t = Transaction(r.gen, r.log)
    x = r.write(t, "row 2")
    r.frame(f"Another transaction inserts: xid {x}.")
    t.rollback()
    r.frame(f"ROLLBACK: an abort record, then {x}'s bits become 10, aborted.")
    a = Transaction(r.gen, r.log)
    x = r.write(a, "session A")
    r.frame(f"Session A inserts: xid {x}. It then waits in pg_sleep(), its transaction open.")
    t = Transaction(r.gen, r.log)
    x = r.write(t, "top level")
    r.frame(f"BEGIN; INSERT: xid {x}, the top level of the next transaction.")
    t.savepoint("a")
    x = r.write(t, "savepoint a")
    r.frame(f"SAVEPOINT a; INSERT: the subtransaction takes an xid of its own, {x}.")
    t.savepoint("b")
    x = r.write(t, "savepoint b")
    r.frame(f"SAVEPOINT b; INSERT: xid {x}.")
    t.rollback_to("b")
    r.frame(f"ROLLBACK TO b: subtransaction {x} aborts on its own, with an abort record of"
            " its own; the transaction goes on.")
    t.release("a")
    r.frame("RELEASE a: nothing is written. Savepoint a's xid joins the top level's list of"
            " committed subtransactions.")
    top = t.stack[0].xid[0]
    r.per_bit = lambda x, old, new: (
        "COMMIT: the commit record lists the subtransaction. Then the bits change in three"
        f" steps, as clog.c orders them (the recording can't see the steps): first {x} goes"
        " to 11, sub-committed ..."
        if new == 3 else f"... then the top level, {x}, to 01. A reader that finds 11 looks"
        " up the parent in pg_subtrans, so from here both count as committed ..."
        if x == top else f"... and last {x}, from 11 to 01.")
    t.commit()
    r.per_bit = None
    same = r.clog.segment(0) == bytes.fromhex(r.part["mid"])
    r.frame("CHECKPOINT writes the page. Compared with PostgreSQL's pg_xact/0000 after its"
            " CHECKPOINT: " + ("the same bytes." if same else "DIFFERENT."), "mid")
    a.rollback()
    same = r.clog.segment(0) == bytes.fromhex(r.part["after"])
    r.frame("pg_terminate_backend() ends session A. Its backend writes an abort record for"
            f" {r.part['xids']['open']} before it exits, and the bits become 10."
            " After the next CHECKPOINT, " + ("the same bytes as" if same else "DIFFERENT from")
            + " PostgreSQL's file.", "after")

    p2 = fixture["part2"]
    r = Run(p2, "pg_xact/0000, the last byte of page 0 and the first of page 1",
            [(0, 8191), (1, 0)])
    r.who.update({x: "the script" for x in range(p2["taken_from"], p2["xids"][0])})
    r.frame(f"Later: the script has taken xids {p2['taken_from']} to 32765, one committed"
            f" transaction each, and checkpointed. Next xid {r.gen.next_xid}. Page 1, for xids"
            " 32768 to 65535, doesn't exist yet: the file is 8192 bytes.")
    for i, x0 in enumerate(p2["xids"]):
        t = Transaction(r.gen, r.log)
        x = r.write(t, f"row {7 + i}")
        r.frame(f"INSERT: xid {x}." + (
            " The first xid of page 1: before handing it out, GetNewTransactionId() zeroes"
            " the page and logs that it did (CLOG ZEROPAGE)." if x == 32768 else ""))
        t.commit() if i % 2 == 0 else t.rollback()
        r.frame(("COMMIT" if i % 2 == 0 else "ROLLBACK") + f": {x} becomes "
                + ("01." if i % 2 == 0 else "10."))
    same = r.clog.segment(0) == bytes.fromhex(r.part["after"])
    r.frame("CHECKPOINT: pg_xact/0000 is now 16384 bytes, two pages, and "
            + ("the same as" if same else "DIFFERENT from") + " PostgreSQL's.", "after")
    print(json.dumps({"frames": frames}))
    return 0


# Lesson 10's statements as tinypg runs them: (kind, id of the row, new
# values from old). The table's primary key is on column 1, so that column
# is both indexed and a key.
VERSION_STEPS = [
    ("update", 1, lambda r: [r[0], r[1] + 10]),
    ("update", 1, lambda r: [r[0], r[1] + 10]),
    ("update", 2, lambda r: [20, r[1]]),
    ("delete", 3, None),
    ("update", 1, lambda r: [r[0], 0]),
]
VERSION_INDEXED, VERSION_KEYS = {0}, {0}


def live_version(page, desc, row_id):
    """The version of row row_id that a statement would change: its id
    matches and no one has set its xmax (simplified: the server decides
    with a snapshot and the commit log, lesson 12)."""
    from .versions import HEAP_XMAX_INVALID
    for n in range(1, page.max_offset() + 1):
        tup = page.get_item(n)
        h = read_header(tup)
        if h["infomask"] & HEAP_XMAX_INVALID and deform_tuple(tup, desc)[0] == row_id:
            return n, deform_tuple(tup, desc)
    raise LookupError(f"no live version of id {row_id}")


def apply_version_step(page, desc, step, spec, cid=0):
    """One of VERSION_STEPS on page, with the recorded xid. Returns
    (old offnum, new offnum or None, hot, key_changed)."""
    from .heaptuple import form_tuple
    from .versions import heap_delete, heap_update
    kind, row_id, fn = spec
    off, old = live_version(page, desc, row_id)
    if kind == "delete":
        heap_delete(page, 0, off, step["xid"], cid)
        return off, None, False, True
    new = fn(old)
    changed = {i for i, (a, b) in enumerate(zip(old, new)) if a != b}
    indexed, key = bool(changed & VERSION_INDEXED), bool(changed & VERSION_KEYS)
    tup = form_tuple(new, desc, xmin=step["xid"], cid=cid)
    newoff = heap_update(page, 0, off, tup, step["xid"], cid, indexed, key)
    return off, newoff, not indexed, key


def masked(data):
    """A page without pd_lsn and pd_checksum: tinypg writes no WAL for
    these steps and leaves the checksum to the write."""
    return bytes(8) + bytes(2) + bytes(data[10:])


def version_rows(page):
    from .versions import flag_names
    rows = []
    for n in range(1, page.max_offset() + 1):
        h = read_header(page.get_item(n))
        rows.append({"lp": n, "xmin": h["xmin"], "xmax": h["xmax"],
                     "ctid": f"({h['ctid'][0]},{h['ctid'][1]})",
                     "flags": [f.removeprefix("HEAP_") for f in
                               flag_names(h["infomask"], h["infomask2"])]})
    return rows


def version_visible(status):
    """Simplified visibility for after all these transactions ended: the
    inserter committed and the deleter or updater, if any, did not."""
    from .versions import HEAP_XMAX_INVALID

    def visible(h):
        if status.get(h["xmin"]) != "committed":
            return False
        return bool(h["infomask"] & HEAP_XMAX_INVALID) or status.get(h["xmax"]) != "committed"
    return visible


def cmd_versions(args):
    """Lesson 10: each recorded statement applied by tinypg to the page as
    PostgreSQL left it before the statement, compared with the page
    PostgreSQL had right after it; then currtid2()'s chain following."""
    from .versions import latest_tid
    with open(args.fixture) as f:
        fixture = json.load(f)
    desc = make_desc(fixture["columns"])
    ok = True
    for step, spec in zip(fixture["steps"], VERSION_STEPS):
        page = Page(bytearray.fromhex(step["before"]))
        off, new, hot, key = apply_version_step(page, desc, step, spec)
        what = (f"version at lp {off} gets xmax {step['xid']}" if new is None else
                f"lp {off} -> new version at lp {new}" + (", HOT" if hot else ", not HOT")
                + (", key changed" if key else ""))
        print(f"{step['sql']}  (xid {step['xid']}): {what}")
        for r in version_rows(page):
            print(f"  {r['lp']:>2}  xmin {r['xmin']:<4} xmax {r['xmax']:<4} {r['ctid']:<6}"
                  f"  {' '.join(r['flags'])}")
        same = masked(page.data) == masked(bytes.fromhex(step["after"]))
        ok &= same
        print("  the page, pd_lsn and pd_checksum aside: "
              + ("the same as PostgreSQL's after the statement" if same else "DIFFERENT"))
    page = Page(bytearray.fromhex(fixture["final"]))
    status = {int(k): v for k, v in fixture["status"].items()}
    print("latest versions, following t_ctid from each row's first version:")
    for tid, want in fixture["latest"].items():
        b, o = (int(x) for x in tid.strip("()").split(","))
        got, path = latest_tid(page, b, o, version_visible(status))
        same = list(got) == want
        ok &= same
        print(f"  {tid}: path {' -> '.join(map(str, path))}, latest ({got[0]},{got[1]})"
              f"; PostgreSQL's currtid2() said ({want[0]},{want[1]})")
    return 0 if ok else 1



def cmd_trace_versions(args):
    """Lesson 10's figure: the heap page through the recorded statements.
    Frames alternate between a statement as tinypg applies it and the page
    as the server's SELECT after it left it (recorded: the hint bits are
    lesson 12's). The last frames follow t_ctid from each row's first
    version, as heap_get_latest_tid() does."""
    from .versions import latest_tid
    with open(args.fixture) as f:
        fixture = json.load(f)
    desc = make_desc(fixture["columns"])
    frames = []

    def rows(page, changed=(), path=()):
        out = []
        for r in version_rows(page):
            tup = page.get_item(r["lp"])
            r["row"] = ", ".join(map(str, deform_tuple(tup, desc)))
            if r["lp"] in changed:
                r["c"] = changed[r["lp"]]
            if r["lp"] in path:
                r["path"] = True
            out.append(r)
        return out

    def frame(caption, page, changed=(), path=(), same=None):
        frames.append({"caption": caption, "rows": rows(page, dict(changed), path),
                       "prune_xid": page.header().prune_xid, "same": same})

    frame("INSERT INTO accounts VALUES (1, 100), (2, 200), (3, 300): three versions, each"
          f" with xmin {fixture['insert_xid']}, xmax 0 (and XMAX_INVALID: no one has deleted"
          " it) and a t_ctid pointing at itself.", Page(bytearray.fromhex(fixture["inserted"])))
    for i, (step, spec) in enumerate(zip(fixture["steps"], VERSION_STEPS)):
        before = Page(bytearray.fromhex(step["before"]))
        frame(("SELECT * FROM accounts" if i == 0 else "The SELECT after it") +
              " (recorded: PostgreSQL's page): readers set hint bits such as XMIN_COMMITTED"
              " on the versions they check (lesson 12). tinypg starts the next statement from"
              " this page.", before)
        page = Page(bytearray.fromhex(step["before"]))
        off, new, hot, key = apply_version_step(page, desc, step, spec)
        same = masked(page.data) == masked(bytes.fromhex(step["after"]))
        if new is None:
            what = (f"lp {off} gets xmax {step['xid']} and KEYS_UPDATED; its t_ctid stays"
                    " pointing at itself. Nothing is removed.")
        else:
            what = (f"lp {off} gets xmax {step['xid']} and a t_ctid pointing at the new"
                    f" version, lp {new}, whose xmin is {step['xid']}. "
                    + ("HOT: no indexed column changed and the new version is on the same"
                       " page, so the old one is HOT_UPDATED and the new one ONLY_TUPLE."
                       if hot else "Not HOT: the indexed column id changed, and it is the"
                       " primary key, so the old version also gets KEYS_UPDATED."))
        tail = " The transaction then rolls back: nothing on the page changes." \
            if not step["commit"] else ""
        frame(f"{step['sql']} (xid {step['xid']}): {what}{tail} PostgreSQL's page after the"
              " statement: " + ("the same, pd_lsn and pd_checksum aside." if same
                                else "DIFFERENT."),
              page, {off: "old", **({new: "new"} if new else {})}, same=same)
    page = Page(bytearray.fromhex(fixture["final"]))
    status = {int(k): v for k, v in fixture["status"].items()}
    frame("After the last SELECT (recorded): xid 669 aborted, so its version at lp 7 has"
          " XMIN_INVALID and lp 5's xmax 669 has XMAX_INVALID. lp 5 is still row 1's"
          " current version.", page)
    for tid, want in fixture["latest"].items():
        b, o = (int(x) for x in tid.strip("()").split(","))
        got, path = latest_tid(page, b, o, version_visible(status))
        seen = version_visible(status)(read_header(page.get_item(got[1])))
        frame(f"Following t_ctid from {tid}: " + " -> ".join(f"lp {n}" for n in path)
              + (f". The last version on the chain visible after all six transactions is"
                 f" ({got[0]},{got[1]})" if seen else
                 ". No version on the chain is visible (the row was deleted), so the"
                 f" result is the tid it started from, ({got[0]},{got[1]})")
              + f"; PostgreSQL's currtid2() said ({want[0]},{want[1]})."
              + (" lp 5's xmax is marked invalid, so the chain ends there." if o == 1 else ""),
              page, path=path)
    print(json.dumps({"frames": frames}))
    return 0


# ---- lesson 11: snapshots ----

def replay_snapshots(fixture, on_event=None):
    """Lesson 11: run the recorded sessions through tinypg's proc array.
    The xid counter starts at the first recorded insert's xid, with every
    earlier transaction finished. on_event(ev, got, same, world) is called
    after each statement; got is tinypg's answer to what the recording
    shows. Returns True if every answer matched."""
    import re
    from .snapshot import Backend, READ_COMMITTED, REPEATABLE_READ, new_world, row_visible
    events = fixture["events"]
    first = next(ev["xid"] for ev in events if ev["do"] == "write")
    procs, gen, subtrans = new_world(first)
    world = {"procs": procs, "gen": gen, "backends": {}, "rows": {}, "events": []}
    backends, rows = world["backends"], world["rows"]
    ok = True

    def backend(name):
        if name not in backends:
            backends[name] = Backend(name, procs, gen, subtrans)
        return backends[name]

    def visible(b, snap):
        top = (lambda x: subtrans.topmost(x, snap.xmin))
        return sorted(i for i, x in rows.items() if row_visible(x, b, snap, gen.clog, top))

    for ev in events:
        b, do, got, want = backend(ev["s"]), ev["do"], None, None
        if do == "none":
            continue
        if do == "begin":
            b.begin(READ_COMMITTED)
        elif do == "begin rr":
            b.begin(REPEATABLE_READ)
        elif do == "commit":
            b.commit()
        elif do == "rollback":
            b.rollback()
        elif do == "savepoint":
            b.savepoint(ev["sql"].split()[1].rstrip(";"))
        elif do == "write":
            snap, xid = b.run("write")
            rows[int(re.search(r"VALUES \((\d+)\)", ev["sql"]).group(1))] = xid
            got, want = xid, ev["xid"]
        elif do in ("read", "count"):
            snap = b.run("read")
            vis = visible(b, snap)
            if do == "read":
                got = (snap.text(), vis)
                want = (ev["snapshot"], ev["visible"])
            else:
                got = (snap.text(), len(vis), sum(1 for i in vis if i > 100))
                want = (ev["snapshot"], ev["visible"], ev["from_the_loop"])
            world["snapshot"] = snap
        elif do == "loop":
            b.statement()
            xids = []
            for i in range(1, ev["n"] + 1):      # BEGIN ... EXCEPTION blocks
                b.savepoint("loop")
                xids.append(b.write())
                rows[100 + i] = xids[-1]
                b.release("loop")
            b.end_statement()
            world["loop"] = xids
        elif do == "loop-xids":
            b.run("read")
            xids = world["loop"]
            got, want = (min(xids), max(xids), len(set(xids))), (ev["first"], ev["last"], ev["n"])
        elif do == "subxact":
            p = backends["P"].proc
            got, want = (len(p.subxids), p.overflowed), (ev["count"], ev["overflowed"])
        elif do == "activity":
            b.run("read")
            got = [[n, str(backends[n].proc.xid or ""), str(backends[n].proc.xmin or ""),
                    "idle in transaction" if backends[n].tx else "idle"]
                   for n, *_ in ev["rows"]]
            want = ev["rows"]
        else:
            raise ValueError(do)
        same = got == want
        ok &= same
        if on_event:
            on_event(ev, got, same, world)
    return ok


def cmd_snapshots(args):
    """Lesson 11: the recorded sessions replayed by tinypg; each snapshot,
    the rows it sees, and the other answers compared with PostgreSQL's."""
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(ev, got, same, world):
        import re
        do = ev["do"]
        sql = {"write": "INSERT row {}", "read": "SELECT",
               "count": "SELECT count", "loop": "DO: 70 subxacts",
               "subxact": "backend_subxact()", "activity": "pg_stat_activity",
               "loop-xids": "the loop's xmins"}.get(do, ev["sql"].rstrip(";"))
        if do == "write":
            sql = sql.format(re.search(r"VALUES \((\d+)\)", ev["sql"]).group(1))
        if got is None:
            print(f"{ev['s']}  {sql}")
            return
        if do == "write":
            text = f"xid {got}"
        elif do == "read":
            text = f"snapshot {got[0]}, sees {','.join(map(str, got[1]))}"
        elif do == "count":
            text = f"snapshot {got[0]}, sees {got[1]} rows ({got[2]} from the loop)"
        elif do == "loop-xids":
            text = f"loop xids {got[0]} to {got[1]}, {got[2]} of them"
        elif do == "subxact":
            text = f"P caches {got[0]}, overflowed: {'yes' if got[1] else 'no'}"
        else:
            text = "; ".join(f"{n}: xid {x or '-'}, xmin {m or '-'}" for n, x, m, _ in got)
        print(f"{ev['s']}  {sql:<18}  {text}  " + ("(same)" if same else "(DIFFERENT)"))

    print("session, statement, and tinypg's answer: (same) where PostgreSQL's was the same")
    ok = replay_snapshots(fixture, show)
    return 0 if ok else 1


def replay_visibility(fixture, on_read=None, d=None):
    """Lesson 12's fixture replayed: the sessions run by lesson 11's
    Backend, so tinypg takes each snapshot itself (and compares it with
    PostgreSQL's); each read checks the page PostgreSQL had just before it
    with satisfies_mvcc() and sets hint bits as allowed, and the result is
    compared with the rows PostgreSQL returned and with the page it had
    right after, byte for byte. A statement that also wrote (the WITH
    clauses) is checked on the page after it, where its own change is.
    The last read follows a checkpoint; it goes through a buffer pool with
    checksums on and a WAL positioned where the server's was, and must log
    the same full-page image. on_read(ev, result, same) is called for each
    read; d is a scratch directory for that table's file."""
    import tempfile
    from .heaptuple import deform_tuple
    from .page import Page
    from .snapshot import READ_COMMITTED, REPEATABLE_READ, Backend, new_world
    from .visibility import GroupLSNs, Reader, scan_buffer, scan_page
    events = fixture["events"]
    first = next(ev["xid"] for ev in events if ev["do"] == "write")
    procs, gen, subtrans = new_world(first)
    backends, asynchronous, lsns = {}, set(), GroupLSNs()
    last_read = max(i for i, ev in enumerate(events) if ev["do"] == "read")
    desc = make_desc(["int4"])
    ok = True

    def backend(name):
        if name not in backends:
            backends[name] = Backend(name, procs, gen, subtrans)
        return backends[name]

    for i, ev in enumerate(events):
        b, do = backend(ev["s"]), ev["do"]
        if do == "none":
            if "synchronous_commit = off" in ev["sql"]:
                asynchronous.add(ev["s"])
        elif do in ("begin", "begin rr"):
            b.begin(REPEATABLE_READ if do == "begin rr" else READ_COMMITTED)
        elif do == "commit":
            b.commit()
        elif do == "rollback":
            b.rollback()
        elif do == "snapshot":
            ok &= b.run("read").text() == ev["snapshot"]
        elif do == "write":
            _, xid = b.run("write")
            ok &= xid == ev["xid"]
            if ev["s"] in asynchronous:               # committed by now: autocommit
                lsns.async_commit([xid], fixture["async_commit"]["end"])
        elif do in ("read", "write+read"):
            implicit = b._implicit()
            snap = b.statement()
            xid = b.write() if do == "write+read" else None
            reader = Reader(snap, b.is_current, gen.clog.get, commit_lsn=lsns,
                            flushed=ev["flushed"])
            page = Page(bytearray.fromhex(ev["after" if xid else "before"]))
            logged = None
            if i == last_read:
                (visible, cases, changed), logged, page = pooled_scan(
                    fixture, page, reader, d or tempfile.mkdtemp(prefix="tinypg-"))
            else:
                visible, cases, changed = scan_page(page, reader)
            ids = [deform_tuple(page.get_item(n), desc)[0] for n in visible]
            b.end_statement()
            if implicit:
                b.commit()
            after = bytes.fromhex(ev["after"])
            same_page = page.data == after if not logged else masked(page.data) == masked(after) \
                and page.header().lsn == fixture["fpi"]["end"]
            result = {"snapshot": snap.text(), "curcid": snap.curcid, "visible": ids,
                      "cases": cases, "changed": changed, "logged": logged,
                      "same_page": same_page, "xid": xid}
            same = (snap.text() == ev["snapshot"] and ids == ev["visible"] and same_page
                    and xid == ev.get("xid")
                    and (not logged or logged == (fixture["fpi"]["start"], fixture["fpi"]["end"])))
            ok &= same
            if on_read:
                on_read(ev, result, same)
        else:
            raise ValueError(do)
    return ok


def pooled_scan(fixture, page, reader, d):
    """The last read of lesson 12's fixture, through shared buffers: the
    page as a file (with its checksum, which the in-memory copy needn't
    have right), read into a pool with checksums on, scanned."""
    from .bufmgr import MAIN_FORKNUM, FileSmgr, RelFileLocator, SharedBuffers
    from .checksum import page_set_checksum
    from .page import Page
    from .visibility import scan_buffer
    from .wal import WAL
    f = fixture["fpi"]
    wal = WAL(f["start"], f["prev"], 1, fixture["sysid"], fixture["seg_size"])
    wal.redo_lsn = fixture["redo"]
    pool = SharedBuffers(16, FileSmgr(), data_checksums=True)
    pool.wal = wal
    data = bytearray(page.data)
    page_set_checksum(data, 0)
    path = os.path.join(d, "items")
    with open(path, "wb") as fh:
        fh.write(data)
    t = HeapFile(path, ["int4"], pool=pool, locator=RelFileLocator(*fixture["locator"]), wal=wal)
    buf = t.backend.read_buffer(t.locator, MAIN_FORKNUM, 0)
    result, logged = scan_buffer(t.backend, buf, reader)
    out = Page(bytearray(t.backend.page(buf).data))
    t.backend.unpin(buf)
    return result, logged, out


def cmd_visibility(args):
    """Lesson 12: each recorded read replayed by tinypg, tuple by tuple:
    which rule decided, the hint bits set (and those the commit-LSN rule
    held back), and the answer compared with PostgreSQL's."""
    from .versions import flag_names
    with open(args.fixture) as f:
        fixture = json.load(f)

    def bits(mask):
        return " ".join(n.removeprefix("HEAP_") for n in flag_names(mask, 0)) or "-"

    def show(ev, r, same):
        what = "WITH ... SELECT" if ev["do"] == "write+read" else "SELECT"
        print(f"{ev['s']}  {what}, snapshot {r['snapshot']}, command id {r['curcid']}")
        for off, (case, set_, refused) in r["cases"].items():
            note = f"sets {bits(set_)}" if set_ else ""
            if refused:
                note += f"holds back {bits(sum(refused))} (commit not flushed)"
            print(f"   lp {off}  {'sees ' if off in r['visible_lps'] else 'skips'}  "
                  f"{case:<44} {note}".rstrip())
        tail = "page unchanged" if not r["changed"] else "page dirtied"
        if r["logged"]:
            tail += f", FPI_FOR_HINT logged at {lsn_text(r['logged'][0])}"
        print(f"   sees {','.join(map(str, r['visible'])) or 'nothing'}; {tail}  "
              + ("(same)" if same else "(DIFFERENT)"))

    def on_read(ev, r, same):
        r["visible_lps"] = r["visible"]          # row N is lp N in this table
        show(ev, r, same)

    print("each read: per line pointer, the rule that decided and the hint bits;"
          " (same) where PostgreSQL's rows and page after the read were the same")
    ok = replay_visibility(fixture, on_read)
    return 0 if ok else 1


def wal_plan(description):
    """The redirected, dead and unused arrays and the conflict horizon from
    pg_walinspect's description of a PRUNE_ON_ACCESS record."""
    def arr(name):
        m = re.search(name + r": \[([^]]*)\]", description)
        return [x.strip() for x in m.group(1).split(",")] if m else []
    return {"horizon": int(re.search(r"snapshotConflictHorizon: (\d+)", description).group(1)),
            "redirected": [tuple(map(int, x.split("->"))) for x in arr("redirected")],
            "dead": [int(x) for x in arr("dead")], "unused": [int(x) for x in arr("unused")]}


def replay_pruning(fixture, on_event=None):
    """Lesson 13's fixture replayed: the sessions run by lesson 11's Backend
    on a proc array that keeps each backend's horizon bounds. Each
    statement that scans the table first gets heap_page_prune_opt() on the
    page PostgreSQL had just before it; whether it pruned must match the
    WAL (a PRUNE_ON_ACCESS record or none), and so must the plan. A read
    then checks the page with lesson 12's scan, and the page must be
    PostgreSQL's after the read, byte for byte but for pd_lsn and the
    checksum. The index read follows the index's TIDs through the HOT
    chains. on_event(ev, result, same) for each statement on the table."""
    from .prune import Horizons, hot_search, prune_opt
    from .snapshot import READ_COMMITTED, REPEATABLE_READ, Backend, new_world
    from .visibility import Hints, Reader, satisfies_mvcc, scan_page
    events = fixture["events"]
    first = next(ev["xid"] for ev in events if ev["do"] == "write")
    _, gen, subtrans = new_world(first)
    procs = Horizons(first - 1, fixture["oldest_xid"])
    backends = {}
    desc = make_desc(["int4", "int4", "text"])
    ok = True

    def backend(name):
        if name not in backends:
            backends[name] = Backend(name, procs, gen, subtrans)
        return backends[name]

    def row(page, off):
        rid, balance, _ = deform_tuple(page.get_item(off), desc)
        return rid, balance

    for ev in events:
        b, do = backend(ev["s"]), ev["do"]
        if do == "none":
            continue
        if do in ("begin", "begin rr"):
            b.begin(REPEATABLE_READ if do == "begin rr" else READ_COMMITTED)
            continue
        if do == "commit":
            b.commit()
            continue
        if do == "rollback":
            b.rollback()
            continue
        if do == "snapshot":
            ok &= b.run("read").text() == ev["snapshot"]
            continue
        implicit = b._implicit()
        snap = b.statement()
        reader = Reader(snap, b.is_current, gen.clog.get)
        scans = not ev["sql"].startswith("INSERT")      # an INSERT reads no page
        page = Page(bytearray.fromhex(ev["before"])) if scans else None
        decision = prune_opt(page, reader, procs, b.proc, read_only=do != "write") \
            if scans else None
        pruned = bool(decision and decision.plan and decision.plan.do_prune)
        same = pruned == any(t == "PRUNE_ON_ACCESS" for t, _ in ev["heap2"])
        if pruned:
            want = wal_plan(next(d for t, d in ev["heap2"] if t == "PRUNE_ON_ACCESS"))
            plan = decision.plan
            same &= want == {"horizon": plan.conflict_xid, "redirected": plan.redirected,
                             "dead": plan.dead, "unused": plan.unused}
        result = {"snapshot": snap.text(), "decision": decision, "page": page}
        if do == "write":
            xid = b.write()
            same &= xid == ev["xid"]
        elif do == "read":
            visible, _, _ = scan_page(page, reader)
            seen = [row(page, off) for off in visible]      # a seq scan: line pointer order
            result["visible"] = seen
            same &= [f"{i}:{bal}" for i, bal in seen] == ev["visible"]
            same &= snap.text() == ev["snapshot"]
        elif do == "index read":
            def visible(off):
                lp = page.item_id(off)
                h = read_header(page.data[lp.off:lp.off + SIZEOF_HEAP_TUPLE_HEADER])
                hints = Hints(reader, page.header().lsn)
                ok_, _ = satisfies_mvcc(h, reader, hints)
                return ok_
            wanted = {int(x) for x in re.findall(r"\d+", ev["sql"].split("IN")[1])}
            found = []
            for ctid, key in fixture["index"]:
                if key in wanted:
                    off, path = hot_search(page, int(ctid.strip("()").split(",")[1]), visible)
                    if off is not None:
                        found.append((ctid, path, off) + row(page, off))
            result["found"] = found
            same &= [[f"(0,{off})", str(i), str(bal)] for _, _, off, i, bal in found] \
                == ev["rows"]
        b.end_statement()
        if implicit:
            b.commit()
        if do != "write":
            same &= masked(page.data) == masked(bytes.fromhex(ev["after"]))
        ok &= same
        if on_event:
            on_event(ev, result, same)
    return ok


def cmd_pruning(args):
    """Lesson 13: each recorded statement on the table, replayed: whether
    heap_page_prune_opt() pruned and why not, the plan when it did, and for
    the reads the page afterwards, compared with PostgreSQL's."""
    with open(args.fixture) as f:
        fixture = json.load(f)

    def what(ev):
        sql = ev["sql"]
        if sql.startswith("SELECT pg_current_snapshot()"):
            return "SELECT (seq scan)"
        if sql.startswith("SELECT ctid"):
            return "SELECT (index scan)"
        return sql.split(" RETURNING")[0].replace(", repeat('x', 700)", ", ...")

    def show(ev, r, same):
        d = r["decision"]
        print(f"{ev['s']}  {what(ev)}")
        if d is None:
            print("   no scan, no pruning")
        elif d.why == "no prune_xid":
            print("   pd_prune_xid is 0: nothing to prune")
        else:
            horizon = f"horizon {d.horizon}" + (" (recomputed)" if d.recomputed else "")
            if d.why == "prune_xid not removable":
                print(f"   pd_prune_xid {d.prune_xid}, {horizon}: not removable yet")
            elif d.plan is None:
                print(f"   pd_prune_xid {d.prune_xid}, {horizon}: removable;"
                      f" {d.why.replace('free space', 'but room')}")
            else:
                p = d.plan
                print(f"   pd_prune_xid {d.prune_xid}, {horizon}: removable;"
                      f" room {d.free} < 819: prune")
                verdicts = ", ".join(f"{off} {v}" for off, v in sorted(p.htsv.items()))
                print(f"   tuples: {verdicts}")
                parts = []
                if p.redirected:
                    parts.append("redirect " + ", ".join(f"{a}->{t}" for a, t in p.redirected))
                if p.dead:
                    parts.append("dead " + ", ".join(map(str, p.dead)))
                if p.unused:
                    parts.append("unused " + ", ".join(map(str, p.unused)))
                h = r["page"].header()
                print(f"   {'; '.join(parts)}; conflict horizon {p.conflict_xid}")
                print(f"   after: pd_prune_xid {h.prune_xid}, lower {h.lower}, upper {h.upper},"
                      f" room {r['page'].heap_free_space()}"
                      + (", all-visible" if p.do_set_vm else ""))
        if "visible" in r:
            print("   sees " + ", ".join(f"{i}:{bal}" for i, bal in r["visible"]))
        if "found" in r:
            for ctid, path, off, i, bal in r["found"]:
                print(f"   index {ctid} -> lp {' -> '.join(map(str, path))}: row {i}, {bal}")
        print("   " + ("(same)" if same else "(DIFFERENT)"))

    print("each statement on the table: heap_page_prune_opt() and what it did (room:"
          " PageGetHeapFreeSpace(), the free space less one line pointer);"
          " (same) where PostgreSQL's WAL, rows and page agree")
    ok = replay_pruning(fixture, show)
    return 0 if ok else 1


def vacuum_wal(rows):
    """A VACUUM's WAL records as the recorder saved them (start LSN,
    relation, block, type, description), one entry per record: its type
    and description, and the arrays and flags in the description."""
    recs, seen = [], set()
    for start, rel, blk, rtype, desc in rows:
        if rtype == "FPI_FOR_HINT" or start in seen:
            continue
        seen.add(start)
        r = {"type": rtype, "rel": rel, "description": desc}
        if rtype.startswith("PRUNE_"):
            r.update(wal_plan(desc.replace(", isCatalogRel", "snapshotConflictHorizon: 0,"
                                           " isCatalogRel", 1) if desc.startswith(",") else desc))
            m = re.search(r"vm_flags: 0x(\w+)", desc)
            r["vm_flags"] = int(m.group(1), 16) if m else 0
        if rtype == "VACUUM":
            m = re.search(r"deleted: \[([^]]*)\]", desc)
            r["deleted"] = [int(x) for x in m.group(1).split(",") if x.strip()]
        recs.append(r)
    return recs


def replay_vacuum(fixture, on_event=None):
    """Lesson 14's fixture replayed: the sessions run by lesson 11's Backend
    on lesson 13's proc array; at each VACUUM of accounts, tinypg's VACUUM
    runs on the page and the index entries PostgreSQL had just before it,
    with OldestXmin from tinypg's own proc array. Its report lines must be
    in PostgreSQL's VACUUM (VERBOSE) output; its page must be PostgreSQL's
    after the VACUUM, byte for byte but for pd_lsn and the checksum; its
    index entries must be the ones left; and its three phases must match
    the WAL records (the first pass's PRUNE_VACUUM_SCAN, the B-tree's
    VACUUM, the second pass's PRUNE_VACUUM_CLEANUP). For the other table
    only the bypass decision is checked, from the counts PostgreSQL
    printed. on_event(ev, result, same) for each VACUUM."""
    from .clog import ABORTED, COMMITTED
    from .prune import Horizons
    from .snapshot import READ_COMMITTED, REPEATABLE_READ, Backend, new_world
    from .vacuum import Index, VacuumVis, bypass_index_vacuuming, heap_vacuum_rel, oldest_xmin
    from .visibility import Reader
    events = fixture["events"]
    first = next(ev["xid"] for ev in events if ev["do"] == "write")
    _, gen, subtrans = new_world(first)
    procs = Horizons(first - 1, fixture["oldest_xid"])
    backends = {}
    ok = True

    def backend(name):
        if name not in backends:
            backends[name] = Backend(name, procs, gen, subtrans)
        return backends[name]

    def tid(text):
        return tuple(int(x) for x in text.strip("()").split(","))

    for ev in events:
        do = ev["do"]
        if do == "none":
            continue
        if do == "vacuum":
            cutoff = oldest_xmin(procs)
            vis = VacuumVis(procs, cutoff)
            reader = Reader(None, lambda x: False, gen.clog.get)
            verbose = ev["verbose"].splitlines()
            result = {"cutoff": cutoff}
            if ev["table"] != "accounts":
                pages = int(re.search(r"pages: \d+ removed, (\d+) remain", ev["verbose"]).group(1))
                lpdead = int(re.search(r"index scan \w+: (\d+) pages", ev["verbose"]).group(1))
                bypass = bypass_index_vacuuming(pages, lpdead)
                result["bypass"] = (pages, lpdead, bypass)
                same = bypass == any(l.startswith("index scan bypassed:") for l in verbose)
                same &= any(l.startswith(f"removable cutoff: {cutoff},") for l in verbose)
            else:
                page = Page(bytearray.fromhex(ev["before"]))
                result["before"] = Page(bytes(page.data))
                index = Index("accounts_pkey", [(tid(c), d) for c, d in ev["index_before"]])
                report, (after,) = heap_vacuum_rel([page], [index], reader, vis)
                result.update(page=page, report=report, index=after, index_before=index)
                same = all(any(l.startswith(mine) or l.endswith(mine) for l in verbose)
                           for mine in report.lines())
                same &= masked(page.data) == masked(bytes.fromhex(ev["after"]))
                same &= [(f"({b},{o})", d) for (b, o), d in after.entries] == \
                    [tuple(x) for x in ev["index_after"]]
                wal = vacuum_wal(ev["wal"])
                result["wal"] = wal
                (_, plan), = report.passes
                scan = [r for r in wal if r["type"] == "PRUNE_VACUUM_SCAN"]
                same &= [(r["redirected"], r["dead"], r["unused"], r["horizon"]) for r in scan] == \
                    [(plan.redirected, plan.dead, plan.unused, plan.conflict_xid)]
                same &= [r["deleted"] for r in wal if r["type"] == "VACUUM"] == \
                    [report.index_deleted["accounts_pkey"]]
                cleanup = [r for r in wal if r["type"] == "PRUNE_VACUUM_CLEANUP"]
                same &= [(r["unused"], bool(r["vm_flags"]), r["horizon"]) for r in cleanup] == \
                    [(u, av, newest if av else 0) for _, u, av, newest in report.cleanup]
            ok &= same
            if on_event:
                on_event(ev, result, same)
            continue
        b = backend(ev["s"])
        if do in ("begin", "begin rr"):
            b.begin(REPEATABLE_READ if do == "begin rr" else READ_COMMITTED)
        elif do == "commit":
            b.commit()
        elif do == "rollback":
            b.rollback()
        elif do == "snapshot":
            ok &= b.run("read").text() == ev["snapshot"]
        elif do == "write":
            implicit = b._implicit()
            b.statement()
            ok &= b.write() == ev["xid"]
            b.end_statement()
            if implicit:
                b.commit()
    ok &= all(gen.clog.get(x) == {"committed": COMMITTED, "aborted": ABORTED}[v]
              for x, v in fixture["status"].items())
    return ok


def cmd_vacuum(args):
    """Lesson 14: each recorded VACUUM replayed by tinypg's VACUUM, and
    compared with PostgreSQL's report, page, index entries and WAL."""
    with open(args.fixture) as f:
        fixture = json.load(f)
    fixture["status"] = {int(k): v for k, v in fixture["status"].items()}

    def lps(page):
        names = {0: "unused", 1: "normal", 2: "redirect", 3: "dead"}
        return " ".join(f"{n}:{names[page.item_id(n).flags]}"
                        for n in range(1, page.max_offset() + 1)
                        if page.item_id(n).flags != 1)

    def show(ev, r, same):
        print(f"{ev['s']}  {ev['sql']}")
        print(f"   OldestXmin {r['cutoff']} (tinypg's proc array)")
        if "bypass" in r:
            pages, lpdead, bypass = r["bypass"]
            print(f"   {lpdead} of {pages} pages with LP_DEAD items; threshold"
                  f" int({pages} * 0.02) = {int(pages * 0.02)}: "
                  + ("bypass phases II and III" if bypass else "vacuum the indexes"))
        else:
            rep = r["report"]
            (_, plan), = rep.passes
            parts = []
            if plan.redirected:
                parts.append("redirect " + ", ".join(f"{a}->{t}" for a, t in plan.redirected))
            if plan.dead:
                parts.append("dead " + ", ".join(map(str, plan.dead)))
            if plan.unused:
                parts.append("unused " + ", ".join(map(str, plan.unused)))
            print("   phase I, block 0: " + ("; ".join(parts) or "nothing to prune")
                  + f"; dead items {plan.deadoffsets and sorted(plan.deadoffsets)}")
            for name, deleted in rep.index_deleted.items():
                print(f"   phase II, {name}: delete entries at {deleted}")
            for blkno, unused, av, newest in rep.cleanup:
                print(f"   phase III, block {blkno}: unused {unused}"
                      + (f"; all-visible (newest live xmin {newest})" if av else
                         "; not all-visible"))
            h = r["page"].header()
            print(f"   page: lower {h.lower}, upper {h.upper}, prune_xid {h.prune_xid},"
                  f" flags {h.flags}; {lps(r['page'])}")
            for line in rep.lines():
                print(f"   | {line}")
        print("   " + ("(same)" if same else "(DIFFERENT)"))

    print("each VACUUM: tinypg's three phases; (same) where PostgreSQL's VERBOSE lines,"
          " page (but pd_lsn and pd_checksum), index entries and WAL records agree")
    ok = replay_vacuum(fixture, show)
    return 0 if ok else 1


def replay_vm(fixture, on_event=None):
    """Lesson 15's fixture replayed into tinypg's visibility map: each
    step's WAL records change the map as replay_records() says, and after
    each step the map's page 0 must be PostgreSQL's, byte for byte but for
    pd_lsn and the checksum. Before each VACUUM, scan_blocks() on the map
    must name as many pages as VACUUM (VERBOSE) says it scanned. For each
    index-only scan, heap_fetches() over the rows' TIDs must give EXPLAIN's
    "Heap Fetches"; a fetch from a page that the scan's own WAL shows set
    all-visible (PRUNE_ON_ACCESS) sets the bit then. on_event(ev, result,
    same) for each step."""
    from .vm import VisibilityMap, heap_fetches, replay_records, scan_blocks
    vm = VisibilityMap()
    rel_pages = fixture["rel_pages"]
    tids = [tuple(fixture["tids"][k]) for k in sorted(fixture["tids"], key=int)]
    ok = True
    for ev in fixture["events"]:
        result, same = {}, True
        if ev["do"] == "vacuum":
            blocks, skippedallvis = scan_blocks(vm, rel_pages, ev.get("aggressive", False))
            m = re.search(r"(\d+) scanned", ev["verbose"])
            result.update(scanned=blocks, skippedallvis=skippedallvis,
                          pg_scanned=int(m.group(1)))
            same &= len(blocks) == int(m.group(1))
        if ev["do"] == "ios":
            sets = {}
            for start, fork, blk, rtype, desc in ev["wal"]:
                f = re.search(r"vm_flags: 0x(\w+)", desc)
                if fork == "t" and rtype == "PRUNE_ON_ACCESS" and f:
                    sets[int(blk)] = int(f.group(1), 16)
            n = heap_fetches(tids, vm, lambda b: sets.get(b) and vm.set(b, sets[b]))
            result.update(heap_fetches=n)
            same &= n == ev["heap_fetches"]
        result["applied"] = replay_records(vm, ev["wal"])
        if "vm" in ev:
            mine = masked(vm.pages[0].data) if vm.pages else None
            same &= mine == masked(bytes.fromhex(ev["vm"]))
            result["vm"] = Page(bytes(vm.pages[0].data)) if vm.pages else None
        result["count"] = vm.count()
        ok &= same
        if on_event:
            on_event(ev, result, same)
    return ok


def cmd_vm(args):
    """Lesson 15: the recorded steps replayed into tinypg's visibility map."""
    from .vm import SIZE_OF_PAGE_HEADER
    with open(args.fixture) as f:
        fixture = json.load(f)
    rel_pages = fixture["rel_pages"]

    def ranges(blocks):
        out, start = [], None
        for i, b in enumerate(blocks):
            if start is None:
                start = b
            if i + 1 == len(blocks) or blocks[i + 1] != b + 1:
                out.append(str(start) if start == b else f"{start}-{b}")
                start = None
        return ", ".join(out)

    def show(ev, r, same):
        if ev["do"] == "none":
            return
        print(f"{ev['s']}  {ev['sql'].splitlines()[-1] if ev['do'] == 'ios' else ev['sql'].splitlines()[0]}")
        if "heap_fetches" in r:
            print(f"   heap fetches: {r['heap_fetches']} (EXPLAIN: {ev['heap_fetches']})")
        if "scanned" in r:
            print(f"   pages to scan: {ranges(r['scanned'])}: {len(r['scanned'])} of {rel_pages}"
                  f" (VERBOSE: {r['pg_scanned']} scanned)")
        kinds = {}
        for rtype, blk, what, flags in r["applied"]:
            kinds.setdefault((rtype, what, flags), []).append(blk)
        for (rtype, what, flags), blks in kinds.items():
            print(f"   {rtype}: {what} 0x{flags:02x} on {ranges(sorted(blks))}")
        if r.get("vm") is not None:
            data = r["vm"].data
            used = (rel_pages + 3) // 4
            first = data[SIZE_OF_PAGE_HEADER:SIZE_OF_PAGE_HEADER + used]
            print(f"   map bytes 0-{used - 1}: {first.hex()}; all-visible {r['count'][0]},"
                  f" all-frozen {r['count'][1]}")
        print("   " + ("(same)" if same else "(DIFFERENT)"))

    print("each step: the map changes its WAL records make; (same) where the map's page 0"
          " (but pd_lsn and pd_checksum), the pages VACUUM scans and the heap fetches agree")
    ok = replay_vm(fixture, show)
    return 0 if ok else 1


def lsn_of(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def replay_freeze(fixture, on_event=None):
    """Lesson 16's fixture replayed. At each VACUUM, tinypg's first pass
    with freezing (freeze.lazy_scan_prune()) runs on the page PostgreSQL
    had just before it. Its inputs are what the recorder saved then: the
    table's relfrozenxid and relminmxid, the next xid (OldestXmin too, no
    transaction running), the last checkpoint's redo LSN, the commit log's
    answers and the multixact's members; the next multixact is one past
    the newest the fixture names. Its page must be PostgreSQL's after the
    VACUUM, byte for byte but for pd_lsn and the checksum; its report
    lines (removable cutoff, new relfrozenxid and relminmxid, frozen,
    visibility map) must be in VACUUM (VERBOSE)'s; its freezing must show
    in the WAL as freeze plans in the PRUNE_VACUUM_SCAN record, and its
    hint-bit full page image as an FPI_FOR_HINT record.

    Then the jump: SetTransactionIdLimit() on the oldest xid pg_resetwal
    set must give the wrap limit the server logged, and a snapshot with
    the new next xid must see exactly the rows the server returned, and
    age() of relfrozenxid must be the server's. on_event(ev, result, same)
    for each VACUUM and once for the jump (ev None)."""
    from .clog import COMMITTED
    from .freeze import (lazy_scan_prune, new_relfrozenxid, new_relminmxid,
                         set_transaction_id_limit, vacuum_get_cutoffs, visible_after, xid_age)
    from .page import PD_ALL_VISIBLE
    from .snapshot import xid_precedes
    from .vacuum import VacuumVis
    from .visibility import Reader

    class NoneRunning:
        def in_progress(self, xid):
            return False

    statuses = {int(k): v for k, v in fixture["statuses"].items()}
    reader = Reader(None, lambda x: False,
                    lambda xid: COMMITTED if statuses[xid] == "committed" else None)
    ok = True
    for ev in fixture["vacuums"]:
        multis = ev.get("multis", {})
        next_mxid = max((int(m) for m in multis), default=0) + 1
        next_xid = ev["next_xid"]
        cutoffs, aggressive = vacuum_get_cutoffs(
            ev["relfrozenxid"], ev["relminmxid"], next_xid, next_xid, next_mxid, next_mxid,
            freeze="FREEZE" in ev["sql"])
        page = Page(bytearray.fromhex(ev["before"]))
        was_all_visible = bool(page.header().flags & PD_ALL_VISIBLE)
        trackers = [cutoffs.oldest_xmin, cutoffs.oldest_mxact]
        r = lazy_scan_prune(page, reader, VacuumVis(NoneRunning(), cutoffs.oldest_xmin),
                            cutoffs, trackers, multis, lsn_of(ev["redo_lsn"]))
        lines = [f"removable cutoff: {cutoffs.oldest_xmin},"]
        frozenxid, moved = new_relfrozenxid(ev["relfrozenxid"], trackers[0], next_xid)
        if moved:
            diff = (frozenxid - ev["relfrozenxid"]) & 0xFFFFFFFF
            lines.append(f"new relfrozenxid: {frozenxid}, which is {diff} XIDs ahead")
        minmxid, moved = new_relminmxid(ev["relminmxid"], trackers[1], next_mxid)
        if moved:
            diff = (minmxid - ev["relminmxid"]) & 0xFFFFFFFF
            lines.append(f"new relminmxid: {minmxid}, which is {diff} MXIDs ahead")
        lines.append(f"frozen: {int(r.do_freeze)} pages from table"
                     f" ({100.0 * r.do_freeze:.2f}% of total) had {len(r.plans)} tuples frozen")
        now_visible = bool(page.header().flags & PD_ALL_VISIBLE)
        new_visible = now_visible and not was_all_visible
        lines.append(f"visibility map: {int(new_visible)} pages set all-visible,"
                     f" {int(r.set_all_frozen)} pages set all-frozen"
                     f" ({int(r.set_all_frozen and was_all_visible)} were all-visible)")
        verbose = ev["verbose"].splitlines()
        same = all(any(l.startswith(mine) for l in verbose) for mine in lines)
        same &= aggressive == ev["aggressive"] == any("aggressively" in l for l in verbose)
        same &= masked(page.data) == masked(bytes.fromhex(ev["after"]))
        same &= [list(v) for v in ev["vm"]] == [["t" if now_visible else "f",
                                                "t" if r.set_all_frozen else "f"]]
        result = {"cutoffs": cutoffs, "aggressive": aggressive, "freeze": r, "lines": lines,
                  "page": page}
        rows = [w for w in ev["wal"] if w[1] == ev["table"]]
        result["wal"] = rows
        scan = [w for w in rows if w[3] == "PRUNE_VACUUM_SCAN"]
        groups = {}
        for p in r.plans:
            groups.setdefault((p.xmax, p.infomask, p.infomask2), []).append(p.offset)
        mine = ", ".join(f"{{ xmax: {x}, infomask: {m}, infomask2: {m2}, ntuples: {len(o)},"
                         f" offsets: [{', '.join(map(str, o))}] }}"
                         for (x, m, m2), o in sorted(groups.items()))
        result["plans"] = mine
        same &= len(scan) == 1
        same &= (scan[0][5].partition("plans: [")[2][:-1] if scan else None) == \
            (mine if r.do_freeze else "")
        horizon = r.plan.newest_live_xid if r.plan.do_set_vm else 0
        if r.do_freeze and xid_precedes(horizon, r.pagefrz.conflict_xid):
            horizon = r.pagefrz.conflict_xid
        result["horizon"] = horizon
        same &= f"snapshotConflictHorizon: {horizon}," in scan[0][5]
        same &= any(w[3] == "FPI_FOR_HINT" for w in rows) == r.did_tuple_hint_fpi
        ok &= same
        if on_event:
            on_event(ev, result, same)
    jump = fixture["jump"]
    limits = set_transaction_id_limit(jump["oldest_xid"])
    rows = [(int(lp), int(x), int(m)) for lp, x, m in jump["after"]["rows"]]
    seen = [lp for lp, x, m in rows if visible_after(x, m, jump["next_xid"])]
    relfrozenxid, age = (int(v) for v in jump["after"]["relfrozenxid"][0])
    result = {"limits": limits, "rows": rows, "visible": seen,
              "age": xid_age(relfrozenxid, jump["next_xid"]), "relfrozenxid": relfrozenxid}
    same = [f"DEBUG:  transaction ID wrap limit is {limits.wrap}, limited by database with OID 0"] \
        == jump["after"]["wrap_log"]
    same &= seen == [int(i) for i, in jump["after"]["visible"]]
    same &= result["age"] == age
    ok &= same
    if on_event:
        on_event(None, result, same)
    return ok


def cmd_freeze(args):
    """Lesson 16: the recorded VACUUMs' freezing, and the xid jump."""
    from .freeze import set_transaction_id_limit
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(ev, r, same):
        if ev is None:
            j = fixture["jump"]
            print(f"after pg_resetwal: next xid {j['next_xid']}, oldest xid {j['oldest_xid']}")
            before = int(j["before"]["control"][0][1])
            for name, oldest in (("before", before), ("after", j["oldest_xid"])):
                lim = set_transaction_id_limit(oldest)
                print(f"   limits {name} (oldest xid {oldest}): vacuum {lim.vac},"
                      f" warn {lim.warn}, stop {lim.stop}, wrap {lim.wrap}")
            for lp, xmin, mask in r["rows"]:
                frozen = "frozen" if mask & 0x0300 == 0x0300 else "not frozen"
                print(f"   lp {lp}: xmin {xmin}, {frozen}:"
                      f" {'visible' if lp in r['visible'] else 'not visible'}")
            print(f"   age({r['relfrozenxid']}) = {r['age']}")
            print("   " + ("(same)" if same else "(DIFFERENT)"))
            return
        c, fr = r["cutoffs"], r["freeze"]
        print(ev["sql"])
        print(f"   OldestXmin {c.oldest_xmin}, FreezeLimit {c.freeze_limit},"
              f" OldestMxact {c.oldest_mxact}, MultiXactCutoff {c.multixact_cutoff},"
              f" aggressive {'yes' if r['aggressive'] else 'no'}")
        print(f"   freeze plans: [{r['plans']}], horizon {r['horizon']}" if fr.do_freeze else
              f"   freeze plans discarded, horizon {r['horizon']}")
        print(f"   must freeze: {'yes' if fr.pagefrz.freeze_required else 'no'};"
              f" hint bits cost a full page image: {'yes' if fr.did_tuple_hint_fpi else 'no'};"
              f" all-frozen after: {'yes' if fr.set_all_frozen else 'no'}")
        for line in r["lines"]:
            print("   " + line)
        print("   " + ("(same)" if same else "(DIFFERENT)"))

    print("each VACUUM's first pass with freezing, from PostgreSQL's page before it; (same) where"
          " the page after (but pd_lsn and pd_checksum), the report lines and the WAL agree")
    return 0 if replay_freeze(fixture, show) else 1


def cmd_trace_snapshots(args):
    """Lesson 11's figure: the sessions of the recording up to the end of
    S's transaction (outputs 01 to 06), replayed by tinypg. Each frame is
    the state after one statement: the xids and how each ended so far, and
    for each session holding a snapshot, how that snapshot classes every
    xid. The loop of 07 has too many xids to draw."""
    from .clog import ABORTED, COMMITTED
    from .snapshot import REPEATABLE_READ, xid_in_mvcc_snapshot
    with open(args.fixture) as f:
        fixture = json.load(f)
    events = fixture["events"]
    stop = next(i for i, ev in enumerate(events) if ev["s"] == "P")
    shown = [ev["xid"] for ev in events[:stop] if ev["do"] == "write"]
    frames, last, writer = [], {}, {}

    def caption(ev, got, same, world):
        s, do = ev["s"], ev["do"]
        b, procs = world["backends"][s], world["procs"]
        pg = " PostgreSQL's answer: the same." if same else " PostgreSQL's answer: DIFFERENT."
        if do == "begin":
            return f"{s}: BEGIN, READ COMMITTED. No snapshot and no xid yet."
        if do == "begin rr":
            return (f"{s}: BEGIN ISOLATION LEVEL REPEATABLE READ. Still no snapshot: the"
                    " transaction's first statement takes it.")
        if do == "write":
            if b.tx is None:
                return (f"{s} inserts row {writer[got][1]} and gets xid {got}, then commits at"
                        f" once (autocommit): latestCompletedXid is now"
                        f" {procs.latest_completed}." + pg)
            return (f"{s} inserts row {writer[got][1]} and gets xid {got}. Its transaction stays"
                    " open, so the xid is running." + pg)
        if do in ("commit", "rollback"):
            verb = "commits" if do == "commit" else "rolls back"
            text = f"{s} {verb}"
            if b.last_latest:
                text += (f": xid {b.last_latest} leaves the proc array, and latestCompletedXid"
                         f" is now {procs.latest_completed}")
                if do == "rollback":
                    text += ". An abort counts as completed too"
            else:
                text += ": it had no xid, so no other snapshot changes"
            return text + "."
        if do == "activity":
            return ("C asks pg_stat_activity: between statements Q (READ COMMITTED) holds no xmin,"
                    f" and R (REPEATABLE READ) holds {got[1][2]}, its snapshot's xmin." + pg)
        snap = b.snapshot
        if b.isolation == REPEATABLE_READ and b.tx and b.reads > 1:
            return (f"{s} reads again with the snapshot of its first statement, {snap.text()},"
                    f" so it still sees {rows(got[1])}." + pg)
        if snap.xmin == snap.xmax:
            xmin = "xmin = xmax, since no xid below xmax is running"
        else:
            xmin = (f"xmin = {snap.xmin}, the oldest xid still running"
                    + (", its own" if b.is_current(snap.xmin) else ""))
        return (f"{s} reads, with a new snapshot: {snap.text()}. xmax = latestCompletedXid + 1"
                f" = {snap.xmax}; {xmin}; xip, the other sessions' running xids below xmax: "
                + (", ".join(map(str, snap.xip)) or "none")
                + f". It sees {rows(got[1])}." + pg)

    def rows(ids):
        return ("row " if len(ids) == 1 else "rows ") + ", ".join(map(str, ids))

    def on_event(ev, got, same, world):
        import re
        backends, gen = world["backends"], world["gen"]
        b, do, s = backends[ev["s"]], ev["do"], ev["s"]
        if do == "write":
            writer[got] = (s, int(re.search(r"VALUES \((\d+)\)", ev["sql"]).group(1)))
        if do in ("begin", "begin rr"):
            b.reads = 0
        if do == "read":
            b.reads = getattr(b, "reads", 0) + 1
            last[s] = (b.snapshot, list(got[1]))
        if do in ("commit", "rollback") or (do == "write" and b.tx is None):
            last.pop(s, None)
        for name in [n for n in last if n != s and backends[n].tx is None]:
            del last[name]          # a statement of its own: its snapshot is gone
        xids = []
        for x in shown:
            if x not in writer:
                xids.append({"xid": x, "status": "unused", "who": ""})
                continue
            running = any(bb.proc.xid == x for bb in backends.values())
            st = gen.clog.get(x)
            xids.append({"xid": x, "who": f"{writer[x][0]}: row {writer[x][1]}",
                         "status": "running" if running else
                         {COMMITTED: "committed", ABORTED: "aborted"}.get(st, "running")})
        sess = []
        for name, (snap, vis) in last.items():
            bb = backends[name]
            cells = []
            for x in shown:
                if bb.is_current(x):
                    cells.append("own")
                elif xid_in_mvcc_snapshot(x, snap):
                    cells.append("running" if x in snap.xip else "after")
                elif x not in writer:
                    cells.append("unused")
                else:
                    cells.append({COMMITTED: "committed", ABORTED: "aborted"}[gen.clog.get(x)])
            level = ("repeatable read" if bb.isolation == REPEATABLE_READ else
                     "read committed") if bb.tx else "one statement"
            sess.append({"name": name, "level": level, "snap": snap.text(),
                         "xmin": snap.xmin, "xmax": snap.xmax, "xip": list(snap.xip),
                         "sees": vis, "cells": cells, "holds": bb.proc.xmin or None,
                         "c": "new" if name == s and do == "read" else ""})
        frames.append({"caption": caption(ev, got, same, world), "next": gen.next_xid,
                       "latest": world["procs"].latest_completed, "xids": xids,
                       "sessions": sess})

    replay_snapshots(dict(fixture, events=events[:stop]), on_event)
    print(json.dumps({"frames": frames}))
    return 0

def replay_btree_pages(fixture, on_event=None):
    """Lesson 17's fixture replayed. tinypg builds t_id from t's rows as
    CREATE INDEX does; every page must be PostgreSQL's, byte for byte but
    for pd_lsn and pd_checksum. Then searches: every key on the built
    pages, and every key on the pages after the insert, must lead to the
    leaf item that holds the row's TID. Last, searches that read the root
    as it was before the insert and the other pages as they are after it:
    every key must still be found, some by moving right. on_event(what,
    result, same) for each built page ("page"), each set of searches
    ("searches") and the stale-root search shown in the lesson ("stale")."""
    from .btree import build, get_meta, opaque, items, search, describe, heap_tid, is_leaf, \
        is_rightmost, P_HIKEY, first_data_key
    ok = True
    rows = [(k, (b, o)) for k, b, o in fixture["heap"]]
    order = []
    mine = build(rows, on_page=lambda blkno, level: order.append(blkno))
    theirs = {int(b): Page(bytes.fromhex(h)) for b, h in fixture["build"].items()}
    for blkno in sorted(theirs):
        page = mine.get(blkno)
        same = page is not None and masked(page.data) == masked(theirs[blkno].data)
        ok &= same
        if on_event:
            on_event("page", {"blkno": blkno, "page": page, "order": order}, same)
    after = {int(b): Page(bytes.fromhex(h)) for b, h in fixture["after"].items()}
    added = [(k, (b, o)) for k, b, o in fixture["inserted"]]

    def found(read, key, tid):
        blkno, offnum, _ = search(read, key)
        page = read(blkno)
        return offnum <= page.max_offset() and heap_tid(page.get_item(offnum)) == tid

    for name, pages, keys in (("built", theirs, rows), ("after", after, rows + added)):
        hits = sum(found(pages.__getitem__, k, tid) for k, tid in keys)
        same = hits == len(keys)
        ok &= same
        if on_event:
            on_event("searches", {"pages": name, "keys": len(keys), "found": hits}, same)
    root = get_meta(theirs[0]).root
    stale = lambda blkno: theirs[blkno] if blkno == root else after[blkno]  # noqa: E731
    moved, hits = [], 0
    for k, tid in rows + added:
        steps = []
        blkno, offnum, _ = search(stale, k, steps=steps)
        page = stale(blkno)
        hits += offnum <= page.max_offset() and heap_tid(page.get_item(offnum)) == tid
        if any(s.action == "moveright" for s in steps):
            moved.append(k)
    same = hits == len(rows) + len(added)
    ok &= same
    if on_event:
        on_event("stale", {"root": root, "keys": len(rows) + len(added), "found": hits,
                           "moved": moved}, same)
    return ok


def cmd_btree(args):
    """Lesson 17: CREATE INDEX rebuilt by tinypg, and searches on the
    recorded pages."""
    from .btree import get_meta, opaque, is_leaf, is_rightmost, P_HIKEY, key_of, \
        first_data_key, BTP_META
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(what, r, same):
        mark = "(same)" if same else "(DIFFERENT)"
        if what == "page":
            page = r["page"]
            if page is None:
                print(f"block {r['blkno']}: tinypg has none (DIFFERENT)")
                return
            o = opaque(page)
            if o.flags & BTP_META:
                m = get_meta(page)
                print(f"block {r['blkno']}: metapage, root {m.root} at level {m.level} {mark}")
                return
            n = page.max_offset() - first_data_key(o) + 1
            hikey = "none" if is_rightmost(o) else key_of(page.get_item(P_HIKEY))
            kind = "leaf" if is_leaf(o) else "internal"
            print(f"block {r['blkno']}: level {o.level} {kind}, {n} data items, high key"
                  f" {hikey}, prev {o.prev}, next {o.next} {mark}")
            if r["blkno"] == max(int(b) for b in fixture["build"]):
                print("   written in the order " + ", ".join(map(str, r["order"])) + ", then 0")
        elif what == "searches":
            print(f"searches on the pages {'CREATE INDEX wrote' if r['pages'] == 'built' else 'after the insert'}:"
                  f" {r['found']} of {r['keys']} keys lead to their row's TID {mark}")
        else:
            print(f"searches reading root block {r['root']} as it was before the insert and the"
                  f" other blocks as they are after it: {r['found']} of {r['keys']} keys found,"
                  f" {len(r['moved'])} of them by moving right {mark}")
            if r["moved"]:
                print(f"   moved right: keys {r['moved'][0]} to {r['moved'][-1]}")

    print("tinypg builds t_id from t's rows; (same) where its page is PostgreSQL's, byte for byte"
          " but pd_lsn and pd_checksum")
    return 0 if replay_btree_pages(fixture, show) else 1


def wal_line(kind, d):
    """A tinypg insert event as the B-tree WAL record PostgreSQL writes
    for it, in the short form tools/record_btree_inserts.py gives
    pg_waldump's lines: type, the description's numbers, @ the blocks.
    Lesson 19 adds INSERT_POST, DEDUP and DELETE (without its
    snapshotConflictHorizon)."""
    if kind == "insert":
        if d.get("posting"):
            return f"INSERT_POST {d['offnum']} @{d['blkno']}"
        if d["cblkno"] is None:
            return f"INSERT_LEAF {d['offnum']} @{d['blkno']}"
        return f"INSERT_UPPER {d['offnum']} @{d['blkno']},{d['cblkno']}"
    if kind == "dedup":
        return f"DEDUP {d['nintervals']} @{d['blkno']}"
    if kind == "delete":
        nums = [len(d["deleted"]), len(d["updated"])] + list(d["deleted"])
        for off, ptids in d["updated"]:
            nums += [off, len(ptids)] + list(ptids)
        return f"DELETE {' '.join(map(str, nums))} @{d['blkno']}"
    if kind == "split":
        blks = [d["blkno"], d["rblkno"]] + [b for b in (d["sibling"], d["cblkno"]) if b is not None]
        return (f"SPLIT_{'L' if d['newitemonleft'] else 'R'} {d['level']} {d['firstrightoff']}"
                f" {d['newitemoff']} 0 @{','.join(map(str, blks))}")
    blks = [d["blkno"]] + ([] if d["lblkno"] is None else [d["lblkno"]]) + [0]
    return f"NEWROOT {d['level']} @{','.join(map(str, blks))}"


def heap_tids(runs):
    return [(blk, off + n) for blk, off, count in runs for n in range(count)]


def replay_btree_inserts(fixture, on_step=None, on_event=None):
    """Lesson 18's fixture replayed. tinypg starts from the empty index's
    metapage and makes each of the session's inserts in turn, with the
    heap TIDs the rows got. After each, every page must be PostgreSQL's
    (by a hash of the page without pd_lsn and pd_checksum, or byte for
    byte where the fixture keeps it), and the WAL records PostgreSQL
    wrote must be the ones tinypg's inserts, splits and new roots stand
    for, in order. on_step(step, result, same) after each step;
    on_event(kind, details, index) for every event, for traces."""
    from .btinsert import Index, doinsert
    pages = {0: Page(bytes.fromhex(fixture["empty"][0]))}
    events = []

    def record(kind, **d):
        events.append(wal_line(kind, d))
        if on_event:
            on_event(kind, d, index)

    splits = []

    def record_split(kind, **d):
        if kind == "split":
            splits.append(d)
        record(kind, **d)

    index = Index(pages, record_split)
    ok = True
    for step in fixture["steps"]:
        events.clear()
        splits.clear()
        keys = [2 * i + (1 if step["odd"] else 0) for i in range(step["first"], step["last"] + 1)]
        for key, tid in zip(keys, heap_tids(step["tids"])):
            doinsert(index, key, tid)
        mine = [hashlib.sha256(masked(index.pages[b].data)).hexdigest()
                for b in range(index.nblocks)]
        theirs = step["pages"]
        same_pages = sum(a == b for a, b in zip(mine, theirs)) if len(mine) == len(theirs) else 0
        kept = all(masked(index.pages[int(b)].data) == masked(bytes.fromhex(h))
                   for b, h in step["keep"].items())
        wal = step["wal"]
        same_wal = (len(events) == wal["records"] and
                    hashlib.sha256("\n".join(events).encode()).hexdigest() == wal["sha256"])
        same = same_pages == len(theirs) and kept and same_wal
        ok &= same
        if on_step:
            on_step(step, {"keys": keys, "pages": len(theirs), "same_pages": same_pages,
                           "kept": kept, "records": len(events), "same_wal": same_wal,
                           "not_insert_leaf": [e for e in events
                                               if not e.startswith("INSERT_LEAF")],
                           "meta": index.meta(), "splits": list(splits)}, same)
    return ok


def replay_btree_dedup(fixture, on_step=None, on_event=None):
    """Lesson 19's fixture replayed. Each index starts from its pages as
    the fixture has them before its first step, and tinypg makes each
    statement's index inserts in turn, with the keys and heap TIDs the
    rows got, and for an UPDATE the executor's hint that the key did not
    change. A row version is dead once a later statement's UPDATE replaced
    it: that is all tinypg is told about the heap. After each step every
    page must be PostgreSQL's (as in lesson 18) and the WAL records the
    same, deleted offsets and all. on_step(step, result, same) after each
    step; on_event(kind, details, index) for every event."""
    from .btinsert import Index, doinsert
    events = []
    current = {}

    def record(kind, **d):
        events.append((kind, d))
        if on_event:
            on_event(kind, d, current["index"])

    indexes = {name: Index({b: Page(bytes.fromhex(h)) for b, h in enumerate(hexes)}, record)
               for name, hexes in fixture["start"].items()}
    dead = {name: set() for name in indexes}
    ok = True
    for step in fixture["steps"]:
        events.clear()
        index = current["index"] = indexes[step["index"]]
        gone = dead[step["index"]]
        for stmt in step["statements"]:
            for key, blk, off in stmt["rows"]:
                doinsert(index, key, (blk, off), stmt["unchanged"], lambda tid: tid in gone)
            gone.update(tuple(t) for t in stmt["old"] or [])
        lines = [wal_line(kind, d) for kind, d in events]
        mine = [hashlib.sha256(masked(index.pages[b].data)).hexdigest()
                for b in range(index.nblocks)]
        theirs = step["pages"]
        same_pages = sum(a == b for a, b in zip(mine, theirs)) if len(mine) == len(theirs) else 0
        kept = all(masked(index.pages[int(b)].data) == masked(bytes.fromhex(h))
                   for b, h in step["keep"].items())
        wal = step["wal"]
        same_wal = (len(lines) == wal["records"] and
                    hashlib.sha256("\n".join(lines).encode()).hexdigest() == wal["sha256"])
        same = same_pages == len(theirs) and kept and same_wal
        ok &= same
        if on_step:
            on_step(step, {"pages": len(theirs), "same_pages": same_pages, "kept": kept,
                           "records": len(lines), "same_wal": same_wal,
                           "not_insert_leaf": [x for x in lines
                                               if not x.startswith("INSERT_LEAF")],
                           "events": list(events), "index": index}, same)
    return ok


def cmd_btdedup(args):
    """Lesson 19: the sessions' inserts and UPDATEs made again by tinypg."""
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(step, r, same):
        rows = [row for s in step["statements"] for row in s["rows"]]
        n = len(step["statements"])
        print(f"{step['label']} ({step['index']}): {len(rows)} insert{'s' * (len(rows) > 1)}"
              + (f" from {n} UPDATEs" if step["statements"][0]["unchanged"] and n > 1 else ""))
        print(f"   pages: {r['same_pages']} of {r['pages']} the same"
              f"{'' if r['kept'] else ' (kept pages DIFFERENT)'}")
        print(f"   WAL: {r['records']} B-tree records, PostgreSQL wrote"
              f" {step['wal']['records']}{', the same' if r['same_wal'] else ', DIFFERENT'};"
              " other than INSERT_LEAF:")
        others = r["not_insert_leaf"]
        for line in others if len(others) <= 6 else others[:3] + ["..."] + others[-2:]:
            print(f"      {line if len(line) <= 72 else line[:68] + ' ...'}")
        if len(others) > 6:
            print(f"      ({len(others)} in all)")
        deletes = [d for kind, d in r["events"] if kind == "delete"]
        if len(deletes) > 1:
            reads = {}
            for d in deletes:
                n = len(d["explain"]["visits"])
                reads[n] = reads.get(n, 0) + 1
            print(f"   {len(deletes)} bottom-up passes; heap blocks read: " + ", ".join(
                f"{n} in {reads[n]}" for n in sorted(reads)))
        shown = deletes[:1] + [d for d in deletes if len(d["explain"]["visits"]) > 1][:1]
        for i, d in enumerate(shown):
            x = d["explain"]
            print(f"   pass {deletes.index(d) + 1}{'' if i == 0 else ', the first to read two blocks'}:"
                  f" {x['ntids']} TIDs on block {d['blkno']}, {x['promising']} promising;"
                  f" target {x['target']} bytes")
            g = x["groups"]
            print(f"      heap blocks in order: {g[0][0]} ({g[0][1]} TIDs, {g[0][2]} promising), "
                  + ", ".join(f"{b} ({n}, {p})" for b, n, p in g[1:])
                  + f"; {x['favorable']} favorable")
            for blk, ndead, freed, target in x["visits"]:
                print(f"      read {blk} with target {target}: {ndead} dead, {freed} bytes in all")
            print(f"      deleted {len(d['deleted'])} items")
        print(f"   {'(same)' if same else '(DIFFERENT)'}")

    print("tinypg makes each index insert again on its own copy of the index; records as"
          " 'TYPE numbers @blocks'")
    return 0 if replay_btree_dedup(fixture, show) else 1


def hash_rows(step):
    """A step's rows as (key, heap TID), in the order the index got them."""
    tids = [(blk, off + i) for blk, off, n in step["tids"] for i in range(n)]
    return [(step["first"] + (0 if step["same_key"] else i), tid) for i, tid in enumerate(tids)]


def replay_hash(fixture, on_step=None, on_event=None):
    """Lesson 20's fixture replayed: tinypg makes each table's empty hash
    index and then the recorded inserts, in order. After each step every
    page must be PostgreSQL's but for pd_lsn and pd_checksum, and the WAL
    records the same. Then every row must be found by its key.
    on_step(step, result, same) after each step; on_event(kind, facts,
    index) for every record."""
    from .hashindex import HashIndex, describe, doinsert, search
    events = []
    current = {}

    def record(kind, **facts):
        events.append((kind, facts))
        if on_event:
            on_event(kind, facts, current["index"])

    indexes, rows, ok = {}, {}, True
    for table, hexes in fixture["start"].items():
        indexes[table], rows[table] = HashIndex(on_event=record), []
        ok &= ([masked(p.data) for p in indexes[table].pages]
               == [masked(bytes.fromhex(h)) for h in hexes])
    for step in fixture["steps"]:
        events.clear()
        index = current["index"] = indexes[step["table"]]
        for key, tid in hash_rows(step):
            current["key"] = key
            doinsert(index, key, tid)
            rows[step["table"]].append((key, tid))
        lines = [describe(kind, facts) for kind, facts in events]
        mine = [hashlib.sha256(masked(p.data)).hexdigest() for p in index.pages]
        theirs, wal = step["pages"], step["wal"]
        same_pages = sum(a == b for a, b in zip(mine, theirs)) if len(mine) == len(theirs) else 0
        same_wal = (len(lines) == wal["records"] and
                    hashlib.sha256("\n".join(lines).encode()).hexdigest() == wal["sha256"])
        found = sum(tid in search(index, key)[0] for key, tid in rows[step["table"]][:200])
        same = same_pages == len(theirs) and same_wal and found == min(200, len(rows[step["table"]]))
        ok &= same
        if on_step:
            on_step(step, {"pages": len(theirs), "same_pages": same_pages, "records": len(lines),
                           "same_wal": same_wal, "events": list(events), "index": index}, same)
    return ok


def cmd_hash(args):
    """Lesson 20: the recorded inserts made again by tinypg's hash index."""
    from .hashindex import opaque
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(step, r, same):
        m = r["index"].meta()
        kinds = [kind for kind, _ in r["events"]]
        chains = [r["index"].chain(b) for b in range(m.maxbucket + 1)]
        print(f"{step['table']}, {step['label']}: {sum(n for _, _, n in step['tids'])} inserts,"
              f" {kinds.count('SPLIT_ALLOCATE_PAGE')} splits,"
              f" {kinds.count('ADD_OVFL_PAGE')} overflow pages added,"
              f" {kinds.count('SQUEEZE_PAGE')} freed")
        print(f"   pages: {r['same_pages']} of {r['pages']} the same;"
              f" WAL: {r['records']} records{', the same' if r['same_wal'] else ', DIFFERENT'}")
        print("   items per bucket: " + ", ".join(
            "+".join(str(r["index"].pages[b].max_offset()) for b in chain) for chain in chains))
        print(f"   {'(same)' if same else '(DIFFERENT)'}")

    print("tinypg makes each insert again on its own hash index; a bucket's pages joined by +")
    return 0 if replay_hash(fixture, show) else 1


def cmd_parse(args):
    """Lesson 22: a SELECT's tokens and raw parse tree."""
    from .parser import NotInSubset, ParseError, out, parse, scan, tree
    try:
        if args.tokens:
            print(" ".join(t.kind if t.kind == t.text.lower() else f"{t.kind}({t.text})"
                           for t in scan(args.sql)[:-1]))
        for stmt in parse(args.sql):
            print(out(stmt) if args.raw else "\n".join(tree(stmt)))
    except ParseError as e:
        print(f"ERROR:  {e} (byte {e.location})")
        return 1
    except NotInSubset as e:
        print(f"not in tinypg's subset: {e}")
        return 2
    return 0


def cmd_compare_parser(args):
    """Lesson 22: every recorded statement parsed again. A tree must be the
    server's, character for character, and a syntax error must have its
    message and point at the same character."""
    from .parser import NotInSubset, ParseError, out, parse
    with open(args.fixture) as f:
        fixture = json.load(f)
    differ = 0
    for name in ("chosen", "random"):
        counts = {"trees the same": 0, "errors the same": 0, "outside the subset": 0}
        for sql, theirs in fixture[name]:
            try:
                text = out(parse(sql))
                same = text == theirs.get("trees") or theirs.get("sha256") == hashlib.sha256(
                    text.encode()).hexdigest()[:16]
                kind = "trees the same"
            except ParseError as e:
                text = str(e)
                character = len(sql.encode()[:e.location].decode()) + 1
                same = (text, character) == (theirs.get("error"), theirs.get("character"))
                text += f" at character {character}"
                kind = "errors the same"
            except NotInSubset:
                same, kind = True, "outside the subset"
            if same:
                counts[kind] += 1
            else:
                differ += 1
                print(f"DIFFERENT: {sql}\n  tinypg: {text}\n  server: {theirs}")
        print(f"{len(fixture[name])} {name} statements: "
              + ", ".join(f"{n} {k}" for k, n in counts.items()))
    return 1 if differ else 0


def hex_reader(hexes):
    """A read function over pages kept as hex."""
    pages = [Page(bytes.fromhex(h)) for h in hexes]
    return lambda blkno: pages[blkno]


def cmd_gin(args):
    """Lesson 21: the GIN index's entries against the table's rows, and the
    searches again."""
    from .gin import GinIndex, encode_posting
    with open(args.fixture) as f:
        g = json.load(f)["gin"]
    rows = {tuple(tid): keys for tid, keys in g["rows"]}
    ok = True

    def check(label, good):
        nonlocal ok
        ok &= good
        print(f"{label}: {'same' if good else 'DIFFERENT'}")

    ix = GinIndex(hex_reader(g["pages"]))
    entries = list(ix.entries())
    print(f"{len(rows)} rows with {sum(map(len, rows.values()))} keys in all,"
          f" {len(entries)} entries in the index")
    for e in entries:
        if e.key in (1, 2, 50, 97):
            tids = ix.rows_of(e)
            where = (f"posting tree, root block {e.tree}" if e.tree is not None
                     else f"list of {len(e.packed)} bytes in the entry")
            print(f"   key {e.key}: {len(tids)} rows, {where}")
    e = next(e for e in entries if e.key == 97)
    tids = ix.rows_of(e)
    print(f"   key 97 starts {', '.join(f'({b},{o})' for b, o in tids[:4])}")
    print(f"   packed {e.packed[:8].hex(' ')} | {e.packed[8:14].hex(' ')} ...")
    check("every entry's rows, from the table's arrays",
          {e.key: ix.rows_of(e) for e in entries}
          == {k: [t for t, keys in rows.items() if k in keys]
              for k in sorted({k for keys in rows.values() for k in keys})})
    check("every list in an entry, packed again",
          all(encode_posting(ix.rows_of(e)) == e.packed for e in entries if e.tree is None))
    for op, queries in (("@>", g["contains"]), ("&&", g["overlaps"])):
        for text, theirs in queries:
            keys = [int(k) for k in text.split(",")]
            ix.reads.clear()
            mine = (ix.contains if op == "@>" else ix.overlaps)(keys)
            check(f"divs {op} '{{{text}}}': {len(mine)} rows, index blocks read"
                  f" {' '.join(map(str, ix.reads))}", [list(t) for t in mine] == theirs)
    ix = GinIndex(hex_reader(g["pending_pages"]))
    check(f"pending list: {len(ix.pending())} rows",
          ix.pending() == {tuple(t): keys for t, keys in g["added"]})
    check("divs @> '{77,91}' with it", ix.contains([77, 91])
          == [t for t, keys in list(rows.items()) + list(ix.pending().items())
              if {77, 91} <= set(keys)])
    ix = GinIndex(hex_reader(g["cleaned_pages"]))
    check("cleaned: no row pending, the same answer",
          not ix.pending() and ix.contains([77, 91])[-1] == tuple(g["added"][-1][0]))
    return 0 if ok else 1


def cmd_gist(args):
    """Lesson 21: the GiST index's boxes against the points under them, and
    the searches again."""
    from .gist import Box, choose, is_leaf, items, nearest, penalties, search
    with open(args.fixture) as f:
        g = json.load(f)["gist"]
    points = {tuple(tid): (x, y) for tid, x, y in g["rows"]}
    read = hex_reader(g["pages"])
    ok = True

    def check(label, good):
        nonlocal ok
        ok &= good
        print(f"{label}: {'same' if good else 'DIFFERENT'}")

    root = items(read(0))
    leaves = [it.block for it in root]
    assert not is_leaf(read(0)) and all(is_leaf(read(b)) for b in leaves)
    print(f"{len(points)} points on {len(leaves)} leaves")
    check("every point, from the table",
          {(it.block, it.offset): (it.box.x1, it.box.y1) for b in leaves for it in items(read(b))}
          == points)

    def around(blkno):
        box, *rest = [it.box for it in items(read(blkno))]
        for b in rest:
            box = box.union(b)
        return box

    check("every box in the root, from the points under it",
          all(it.box == around(it.block) for it in root))
    for text, theirs in g["in_box"]:
        x2, y2, x1, y1 = (float(v) for v in text.replace("(", "").replace(")", "").split(","))
        q = Box(max(x1, x2), max(y1, y2), min(x1, x2), min(y1, y2))
        found, reads = search(read, q)
        check(f"at <@ '{text}': {len(found)} points, index blocks read"
              f" {' '.join(map(str, reads))}", sorted(map(list, found)) == theirs)
    found, reads = nearest(read, 50, 50, 3)
    check(f"nearest three to (50,50): index blocks read {' '.join(map(str, reads))}",
          [list(t) for t, _ in found] == g["nearest"])
    x, y = g["new_point"]
    box = Box(x, y, x, y)
    grow = sorted(penalties(read(0), box))
    print(f"a new point ({x:g},{y:g}): the boxes would grow by "
          + ", ".join(f"{p:.2f} (block {b})" for p, b in grow[:3]) + ", ...")
    check(f"least for block {choose(read(0), box)}; the server chose block {g['went_to'][0]}",
          [choose(read(0), box)] == g["went_to"])
    return 0 if ok else 1


def cmd_btinsert(args):
    """Lesson 18: the session's inserts made again by tinypg."""
    with open(args.fixture) as f:
        fixture = json.load(f)

    def show(step, r, same):
        mark = "(same)" if same else "(DIFFERENT)"
        keys = r["keys"]
        what = f"key {keys[0]}" if len(keys) == 1 else \
            f"{len(keys)} keys, {keys[0]} to {keys[-1]}"
        print(f"{step['label']}: {what}")
        print(f"   pages: {r['same_pages']} of {r['pages']} the same"
              f"{'' if r['kept'] else ' (kept pages DIFFERENT)'}; root {r['meta'].root}"
              f" at level {r['meta'].level}")
        print(f"   WAL: {r['records']} B-tree records, PostgreSQL wrote"
              f" {step['wal']['records']}{', the same' if r['same_wal'] else ', DIFFERENT'};"
              " other than INSERT_LEAF:")
        others = r["not_insert_leaf"]
        shown = others if len(others) <= 8 else others[:4] + ["..."] + others[-3:]
        for line in shown:
            print(f"      {line}")
        if len(others) > 8:
            print(f"      ({len(others)} in all)")
        for d in r["splits"] if len(r["splits"]) <= 2 else []:
            x, ch = d["explain"], d["explain"]["chosen"]
            target = (f"left {round(x['fillfactormult'] * 100)} percent full" if x["usemult"]
                      else "equal free space")
            print(f"   split of block {d['blkno']}: target {target}; {x['candidates']} legal split"
                  f" points, {x['interval']} within the interval")
            print(f"      chosen: before item {ch.firstrightoff}, new item"
                  f" {'left' if ch.newitemonleft else 'right'}; estimated free {ch.leftfree} left,"
                  f" {ch.rightfree} right; distance {ch.curdelta}")
        print(f"   {mark}")

    print("tinypg makes each insert of the session on its own copy of t_id; records as"
          " 'TYPE numbers @blocks'")
    return 0 if replay_btree_inserts(fixture, show) else 1


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m tinypg")
    sub = p.add_subparsers(required=True)
    s = sub.add_parser("inspect", help="print the pages of a table file")
    s.add_argument("file")
    s.add_argument("--types", default="int,text", help="column types, e.g. int,text")
    s.add_argument("--block", type=int)
    s.add_argument("--limit", type=int, default=10, help="items to print per page")
    s.add_argument("--toast", help="the table's TOAST relation file, to read"
                   " out-of-line values")
    s.set_defaults(run=cmd_inspect)
    s = sub.add_parser("fsm", help="print a free space map file's non-zero nodes")
    s.add_argument("file")
    s.set_defaults(run=cmd_fsm)
    s = sub.add_parser("trace", help="page state after each recorded INSERT, as JSON")
    s.add_argument("fixture")
    s.add_argument("--inserts", type=int, default=5)
    s.set_defaults(run=cmd_trace)
    s = sub.add_parser("compare", help="tinypg's pages against PostgreSQL's")
    s.add_argument("fixture")
    s.add_argument("--table", help="only these tables (comma-separated)")
    s.set_defaults(run=cmd_compare)
    s = sub.add_parser("trace-layout", help="where each column of a row goes, as JSON")
    s.add_argument("fixture")
    s.add_argument("rows", nargs="+", help="TABLE or TABLE:N, the Nth row inserted")
    s.set_defaults(run=cmd_trace_layout)
    s = sub.add_parser("trace-toast", help="the toaster's steps for a row, as JSON")
    s.add_argument("fixture")
    s.add_argument("rows", nargs="+", help="TABLE or TABLE:N, the Nth row inserted")
    s.set_defaults(run=cmd_trace_toast)
    s = sub.add_parser("trace-fsm", help="lesson 4's free space map steps, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_fsm)
    s = sub.add_parser("trace-buffers", help="lesson 5's buffer pool steps, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_buffers)
    s = sub.add_parser("waldump", help="lesson 6's WAL bytes, read by tinypg")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_waldump)
    s = sub.add_parser("checksums", help="lesson 7: pg_checksum_page() over recorded pages")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_checksums)
    s = sub.add_parser("trace-checkpoint", help="lesson 7's steps, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_checkpoint)
    s = sub.add_parser("recover", help="lesson 8: crash recovery of a recorded crash")
    s.add_argument("fixture")
    s.add_argument("crash", choices=["crash1", "crash2"])
    s.set_defaults(run=cmd_recover)
    s = sub.add_parser("trace-recovery", help="lesson 8's replay, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_recovery)
    s = sub.add_parser("clog", help="lesson 9: recorded pg_xact files and the records between")
    s.add_argument("fixture")
    s.add_argument("part", choices=["part1", "part2"])
    s.set_defaults(run=cmd_clog)
    s = sub.add_parser("trace-xact", help="lesson 9's sessions and commit log, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_xact)
    s = sub.add_parser("versions", help="lesson 10: UPDATE and DELETE against PostgreSQL's pages")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_versions)
    s = sub.add_parser("trace-versions", help="lesson 10's page through its statements, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_versions)
    s = sub.add_parser("snapshots", help="lesson 11: the recorded sessions' snapshots, replayed")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_snapshots)
    s = sub.add_parser("trace-snapshots", help="lesson 11's sessions and snapshots, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_snapshots)
    s = sub.add_parser("visibility", help="lesson 12: the recorded reads, tuple by tuple")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_visibility)
    s = sub.add_parser("pruning", help="lesson 13: heap_page_prune_opt() on the recorded reads")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_pruning)
    s = sub.add_parser("vacuum", help="lesson 14: the recorded VACUUMs, replayed")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_vacuum)
    s = sub.add_parser("vm", help="lesson 15: the visibility map through the recorded steps")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_vm)
    s = sub.add_parser("freeze", help="lesson 16: the recorded freezing, and the xid jump")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_freeze)
    s = sub.add_parser("btinsert", help="lesson 18: inserts and page splits made again")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_btinsert)
    s = sub.add_parser("btdedup", help="lesson 19: deduplication and bottom-up deletion"
                       " made again")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_btdedup)
    s = sub.add_parser("parse", help="lesson 22: the raw parse tree of a SELECT")
    s.add_argument("sql")
    s.add_argument("--tokens", action="store_true", help="print the tokens first")
    s.add_argument("--raw", action="store_true", help="the tree as the server writes it")
    s.set_defaults(run=cmd_parse)
    s = sub.add_parser("compare-parser", help="lesson 22: trees and errors against the server's")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_compare_parser)
    s = sub.add_parser("gin", help="lesson 21: a GIN index read, and searches on it")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_gin)
    s = sub.add_parser("gist", help="lesson 21: a GiST index on points read, and searches on it")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_gist)
    s = sub.add_parser("hash", help="lesson 20: a hash index grown again, bucket splits and all")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_hash)
    s = sub.add_parser("btree", help="lesson 17: CREATE INDEX rebuilt, and searches")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_btree)
    s = sub.add_parser("trace-wal", help="lesson 6's WAL steps, as JSON")
    s.add_argument("fixture")
    s.set_defaults(run=cmd_trace_wal)
    args = p.parse_args(argv)
    return args.run(args)
