"""python3 -m tinypg inspect | trace | compare | trace-layout

inspect       print the pages of a table file, tinypg's or PostgreSQL's
trace         replay recorded INSERTs, print each page state as JSON (the
              step-through figure in lesson 1 is drawn from this)
compare       replay recorded INSERTs, compare tinypg's pages with PostgreSQL's
trace-layout  how each column of recorded rows is placed in the tuple, as
              JSON (lesson 2's figure)
"""

import argparse
import json
import os
import sys
import tempfile

from .heapfile import HeapFile
from .heaptuple import (SIZEOF_HEAP_TUPLE_HEADER, deform_tuple, fill_tuple,
                        make_desc, read_header)
from .page import BLCKSZ, Page, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, maxalign
from .types import ALIGN, coerce, literal


def lsn_text(lsn):
    return f"{lsn >> 32:X}/{lsn & 0xFFFFFFFF:08X}"


def row_text(values):
    return "(" + ", ".join(literal(v) for v in values) + ")"


def page_state(page, desc):
    """One page as plain data: header fields and every item."""
    h = page.header()
    items = []
    for offnum in range(1, page.max_offset() + 1):
        lp = page.item_id(offnum)
        tup = page.get_item(offnum)
        items.append({"lp": offnum, "off": lp.off, "flags": lp.flags,
                      "len": lp.len, **read_header(tup),
                      "values": deform_tuple(tup, desc)})
    return {"lsn": h.lsn, "checksum": h.checksum, "flags": h.flags,
            "lower": h.lower, "upper": h.upper, "special": h.special,
            "pagesize_version": h.pagesize_version,
            "prune_xid": h.prune_xid, "items": items}


def cmd_inspect(args):
    types = args.types.split(",")
    with open(args.file, "rb") as f:
        raw = f.read()
    for blkno in range(len(raw) // BLCKSZ):
        if args.block is not None and blkno != args.block:
            continue
        s = page_state(Page(raw[blkno * BLCKSZ:(blkno + 1) * BLCKSZ]), make_desc(types))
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


def replay(fixture, path, on_insert=None):
    """Run one table's recorded INSERTs through tinypg, with the server's xids."""
    table = HeapFile(path, fixture.get("columns") or fixture["types"])
    for ins in fixture["inserts"]:
        for row in ins["rows"]:
            row = [coerce(a.type.name, v) for a, v in zip(table.desc, row)]
            tid = table.insert(row, xid=ins["xid"])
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


def cmd_compare(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    for name, tf in fixture_tables(fixture):
        if args.table and name not in args.table.split(","):
            continue
        with tempfile.TemporaryDirectory() as d:
            table = replay(tf, os.path.join(d, "t"))
            mine = [table.read_page(b) for b in range(table.nblocks())]
        theirs = [Page(bytes.fromhex(h)) for h in tf["pages"]]
        rows = sum(len(i["rows"]) for i in tf["inserts"])
        cols = ", ".join(f"{a.name} {a.type.name}"
                         + (" STORAGE PLAIN" if a.storage != a.type.storage == "x" else "")
                         for a in table.desc)
        head = f"{name} ({cols}): " if "tables" in fixture else ""
        print(f"{head}{len(tf['inserts'])} INSERTs, {rows} rows; PostgreSQL wrote"
              f" {len(theirs)} pages, tinypg {len(mine)}")
        compare_pages(theirs, mine)


def layout_frames(name, desc, row, pg_len):
    """Frames for one row: the header, then one frame per column as
    fill_val() places it, with the padding in front of it."""
    data, bitmap, infomask, placed = fill_tuple(row, desc)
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


def main(argv=None):
    p = argparse.ArgumentParser(prog="python3 -m tinypg")
    sub = p.add_subparsers(required=True)
    s = sub.add_parser("inspect", help="print the pages of a table file")
    s.add_argument("file")
    s.add_argument("--types", default="int,text", help="column types, e.g. int,text")
    s.add_argument("--block", type=int)
    s.add_argument("--limit", type=int, default=10, help="items to print per page")
    s.set_defaults(run=cmd_inspect)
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
    args = p.parse_args(argv)
    args.run(args)
