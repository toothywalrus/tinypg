"""Record lesson 5's evidence ("Shared buffers") from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \\
        python3 tools/record_buffers.py --out DIR

Needs psql, a superuser, pg_buffercache in the database, and a server that
nothing else uses, configured with a pool small enough to fill:

    ALTER SYSTEM SET shared_buffers = '128kB';      -- 16 buffers, the minimum
    ALTER SYSTEM SET autovacuum = off;              -- no workers reading catalogs
    ALTER SYSTEM SET bgwriter_lru_maxpages = 0;     -- no background writes
    -- then restart the server; afterwards ALTER SYSTEM RESET each, and restart

The script checks these three settings and stops if any differs. It drops
and recreates the table books (60 pages, frozen and checkpointed), then runs
everything else in ONE psql session, because a new backend reads catalog
pages and would move the clock hand. The session first warms its caches
(the snapshot query, EXPLAIN, a cursor, the pg_buffercache functions) and
evicts books from the pool; the clock hand's position is not shown by any
view, so it is taken as one past the buffer the last warm-up read used,
which is where ClockSweepTick() leaves it. Then come the recorded steps:
TID scans that read one block each, a cursor that keeps a pin, a buffer
marked dirty with pg_buffercache_mark_dirty(), and an eviction attempt, with
a pg_buffercache snapshot of all 16 buffers after each.

Writes:
  DIR/NN-*.txt                       psql output, verbatim, ending with
                                     tinypg's comparison (07)
  tests/fixtures/pg19_buffers.json   every snapshot, the EXPLAIN counts of
                                     each read, the inferred clock hand
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Out, psql, shell, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_buffers.json")
NEEDS = {"shared_buffers": "128kB", "autovacuum": "off", "bgwriter_lru_maxpages": "0"}
PAGES = 60            # 7 rows of 1032 bytes fill a page
READS = 48            # blocks 0 to READS - 1 are read: enough for block 0 to be evicted

SNAP = ("SELECT json_agg(json_build_array(bufferid, relfilenode, reltablespace, reldatabase,"
        " relforknumber, relblocknumber, isdirty, usagecount, pinning_backends)"
        " ORDER BY bufferid) FROM pg_buffercache;")


def read_sql(block):
    return ("EXPLAIN (ANALYZE, BUFFERS, COSTS OFF, TIMING OFF, SUMMARY OFF)\n"
            f"SELECT id FROM books WHERE ctid = '({block},1)';")


def books_bufs(filenode):
    return ("SELECT bufferid, relblocknumber AS block, usagecount, pinning_backends AS pins,"
            " isdirty\nFROM pg_buffercache WHERE relfilenode = "
            f"{filenode}\nORDER BY bufferid;")


class Session:
    """A script for one psql session: shown steps echo their query and print
    psql's table; data steps print one line of JSON or text. Every step is
    preceded by a marker, so the output can be cut back into steps."""

    def __init__(self):
        self.lines = ["\\set ON_ERROR_STOP 1"]
        self.names = []

    def step(self, name, sql, shown=True):
        self.names.append(name)
        self.lines.append(f"\\echo @@{name}")
        if shown:
            self.lines += ["\\pset format aligned", "\\pset tuples_only off",
                           "\\set ECHO queries", sql, "\\set ECHO none"]
        else:
            self.lines += ["\\pset format unaligned", "\\pset tuples_only on", sql]

    def run(self):
        script = "\n".join(self.lines + ["\\echo @@end"]) + "\n"
        run = subprocess.run(["psql", "-X", "-q"], input=script, capture_output=True, text=True)
        if run.returncode != 0:
            sys.exit(f"psql failed:\n{run.stdout[-2000:]}\n{run.stderr}")
        out = run.stdout
        parts = re.split(r"^@@(\S+)\n", out, flags=re.M)
        got = dict(zip(parts[1::2], parts[2::2]))
        assert list(got) == self.names + ["end"], list(got)
        return got


def counts(explain):
    """EXPLAIN's 'Buffers: shared hit=1 read=1 written=1' as a dict."""
    m = re.search(r"Buffers: shared ([^\n]*)", explain)
    return {k: int(v) for k, v in re.findall(r"(\w+)=(\d+)", m.group(1))} if m else {}


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    for name, want in NEEDS.items():
        got = value(f"SHOW {name};")
        if got != want:
            sys.exit(f"{name} is {got}, this recording needs {want} (see the docstring)")

    # Setup, in separate sessions: a frozen 60-page table, checkpointed so
    # that no page of it is dirty, and the names of every relfilenode.
    psql("DROP TABLE IF EXISTS books;", echo=False)
    setup = psql("CREATE TABLE books (id int, body text) WITH (autovacuum_enabled = off);\n"
                 f"INSERT INTO books SELECT i, repeat('x', 1000) FROM generate_series(1, {PAGES * 7}) AS i;\n"
                 "VACUUM (FREEZE) books;\nCHECKPOINT;\n"
                 "SELECT pg_relation_size('books') / 8192 AS pages,"
                 " pg_relation_filenode('books') AS relfilenode;\n"
                 "SHOW shared_buffers;\n")
    filenode = int(value("SELECT pg_relation_filenode('books');"))
    names = {}
    for line in value("SELECT pg_relation_filenode(oid), relname FROM pg_class"
                      " WHERE pg_relation_filenode(oid) IS NOT NULL;").splitlines():
        node, name = line.split("|")
        names[node] = name

    s = Session()
    # warm-up: everything the recorded steps will run, once
    s.step("warm-snap", SNAP, shown=False)
    s.step("warm-summary", "SELECT * FROM pg_buffercache_summary();")
    s.step("warm-books", books_bufs(filenode))
    s.step("warm-evict", "SELECT * FROM pg_buffercache_evict_relation('books');")
    s.step("warm-cursor", "BEGIN;\nDECLARE c CURSOR FOR SELECT id FROM books WHERE ctid = '(59,1)';\n"
                          "FETCH 1 FROM c;\nCLOSE c;\nCOMMIT;", shown=False)
    s.step("warm-dirty", "SELECT m.* FROM pg_buffercache b, pg_buffercache_mark_dirty(b.bufferid) m"
                         f" WHERE relfilenode = {filenode} AND relblocknumber = 59;", shown=False)
    s.step("warm-evict1", "SELECT e.* FROM pg_buffercache b, pg_buffercache_evict(b.bufferid) e"
                          f" WHERE relfilenode = {filenode} AND relblocknumber = 59;", shown=False)
    s.step("warm-read", read_sql(58), shown=False)
    s.step("warm-where", f"SELECT bufferid FROM pg_buffercache WHERE relfilenode = {filenode}"
                         " AND relblocknumber = 58;", shown=False)
    s.step("snap-0", SNAP, shown=False)
    s.step("summary-0", "SELECT * FROM pg_buffercache_summary();")

    # the recorded steps
    steps = []

    def read(block, snap=True):
        n = len(steps)
        steps.append({"do": "read", "block": block})
        s.step(f"step-{n}", read_sql(block))
        s.step(f"snap-{n + 1}", SNAP, shown=False)

    def other(do, sql, **kw):
        n = len(steps)
        steps.append({"do": do, **kw})
        s.step(f"step-{n}", sql)
        s.step(f"snap-{n + 1}", SNAP, shown=False)

    for _ in range(6):                 # one page, read six times
        read(0)
    for b in range(1, 6):              # misses: the hand moves on
        read(b)
    other("pin", "BEGIN;\nDECLARE c CURSOR FOR SELECT id FROM books WHERE ctid = '(1,1)';\n"
                 "FETCH 1 FROM c;", block=1)
    other("show", books_bufs(filenode))
    other("mark_dirty", "SELECT b.bufferid, m.* FROM pg_buffercache b, pg_buffercache_mark_dirty(b.bufferid) m\n"
                        f"WHERE relfilenode = {filenode} AND relblocknumber = 2;", block=2)
    other("evict", "SELECT b.bufferid, e.* FROM pg_buffercache b, pg_buffercache_evict(b.bufferid) e\n"
                   f"WHERE relfilenode = {filenode} AND relblocknumber = 1;", block=1)
    for b in range(6, READS):
        read(b)
    other("show", books_bufs(filenode))
    other("unpin", "CLOSE c;\nCOMMIT;", block=1)
    other("show", "SELECT * FROM pg_buffercache_summary();")
    got = s.run()

    def snap(text):
        rows = json.loads(text)
        return [{"bufferid": r[0],
                 "tag": None if r[1] is None else [int(r[2]), int(r[3]), int(r[1]), r[4], r[5]],
                 "isdirty": r[6], "usagecount": r[7], "pinning_backends": r[8]} for r in rows]

    warm_buf = int(got["warm-where"].strip())
    fixture = {"server": value("SELECT version();"), "table": "books", "relfilenode": filenode,
               "locator": [1663, int(value("SELECT oid FROM pg_database WHERE datname = current_database();")),
                           filenode],
               "names": names, "nbuffers": len(json.loads(got["snap-0"])),
               "hand": warm_buf % len(json.loads(got["snap-0"])),   # inferred: one past warm_buf - 1
               "start": snap(got["snap-0"]), "steps": []}
    for n, st in enumerate(steps):
        st = dict(st)
        st["output"] = got[f"step-{n}"]
        if st["do"] == "read":
            st["explain"] = counts(st["output"])
        st["after"] = snap(got[f"snap-{n + 1}"])
        fixture["steps"].append(st)

    out.save("01-setup.txt", setup)
    out.save("02-start.txt", got["warm-summary"] + got["warm-books"] + got["warm-evict"]
             + got["summary-0"])
    # the outputs the lesson quotes: the first miss and the first hit, the
    # pin and what was tried on it, the read that wrote a dirty page, the end
    st = fixture["steps"]
    kinds = [x["do"] for x in st]
    first_hit = next(n for n, x in enumerate(st) if x.get("explain") == {"hit": 1})
    written = next(n for n, x in enumerate(st) if "written" in x.get("explain", {}))
    pin = kinds.index("pin")
    out.save("03-read.txt", st[0]["output"] + st[first_hit]["output"])
    out.save("04-pin.txt", "".join(x["output"] for x in st[pin:pin + 4]))
    out.save("05-written.txt", st[written]["output"])
    out.save("06-end.txt", "".join(x["output"] for x in st[-3:]))
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    out.save("07-tinypg-compare.txt", shell(
        "python3 -m tinypg compare tests/fixtures/pg19_buffers.json", REPO))
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
