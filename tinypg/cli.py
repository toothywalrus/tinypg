"""python3 -m tinypg inspect | trace | compare

inspect  print the pages of a table file, tinypg's or PostgreSQL's
trace    replay recorded INSERTs, print each page state as JSON (the
         step-through figure in the lesson is drawn from this)
compare  replay recorded INSERTs, compare tinypg's pages with PostgreSQL's
"""

import argparse
import json
import os
import sys
import tempfile

from .heapfile import HeapFile
from .heaptuple import decode_columns, read_header
from .page import BLCKSZ, Page, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER


def lsn_text(lsn):
    return f"{lsn >> 32:X}/{lsn & 0xFFFFFFFF:08X}"


def row_text(values):
    return "(" + ", ".join("NULL" if v is None else repr(v) for v in values) + ")"


def page_state(page, types):
    """One page as plain data: header fields and every item."""
    h = page.header()
    items = []
    for offnum in range(1, page.max_offset() + 1):
        lp = page.item_id(offnum)
        tup = page.get_item(offnum)
        items.append({"lp": offnum, "off": lp.off, "flags": lp.flags,
                      "len": lp.len, **read_header(tup),
                      "values": decode_columns(tup, types)})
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
        s = page_state(Page(raw[blkno * BLCKSZ:(blkno + 1) * BLCKSZ]), types)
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


def replay(fixture, path, on_insert=None):
    """Run the fixture's INSERTs through tinypg, with the server's xids."""
    table = HeapFile(path, fixture["types"])
    for ins in fixture["inserts"]:
        for row in ins["rows"]:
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
        s = page_state(table.read_page(tid[0]), table.types)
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


def cmd_compare(args):
    with open(args.fixture) as f:
        fixture = json.load(f)
    with tempfile.TemporaryDirectory() as d:
        table = replay(fixture, os.path.join(d, "t"))
        mine = [table.read_page(b) for b in range(table.nblocks())]
    theirs = [Page(bytes.fromhex(h)) for h in fixture["pages"]]
    rows = sum(len(i["rows"]) for i in fixture["inserts"])
    print(f"{len(fixture['inserts'])} INSERTs, {rows} rows; PostgreSQL wrote"
          f" {len(theirs)} pages, tinypg {len(mine)}")
    for blkno, (pg, tiny) in enumerate(zip(theirs, mine)):
        differ = [i for i in range(BLCKSZ) if pg.data[i] != tiny.data[i]]
        print(f"block {blkno}: {pg.max_offset()} tuples,"
              f" {BLCKSZ - len(differ)} of {BLCKSZ} bytes identical")
        regions = {}
        for i in differ:
            regions.setdefault(region(i, pg), []).append(i)
        for (name, lo, hi), offs in regions.items():
            print(f"  {name} (bytes {lo}-{hi - 1}): postgres {pg.data[lo:hi].hex()},"
                  f" tinypg {tiny.data[lo:hi].hex()}; {len(offs)} bytes differ")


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
    s.set_defaults(run=cmd_compare)
    args = p.parse_args(argv)
    args.run(args)
