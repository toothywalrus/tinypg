"""Record lesson 8's evidence ("Crash recovery: replaying the log") from a
PostgreSQL 19 cluster of its own, which it crashes twice.

    python3 tools/record_recovery.py --out DIR --workdir SCRATCH/rec8 --port 54322

Needs initdb, pg_ctl, psql, pg_controldata and pg_waldump of PostgreSQL 19
on PATH (or --bindir). It deletes WORKDIR, runs initdb there (data
checksums, C locale, UTF8) and starts the cluster on PORT, listening on a
socket in WORKDIR only, with autovacuum off, no background writer
cleaning, a checkpoint only when asked for, and logs in UTC with no line
prefix. It never touches any other server. At the end it stops the
cluster and leaves WORKDIR for inspection.

Crash 1, full_page_writes on (the default). Two tables, stock and tally,
each 10 rows of 1000 bytes: seven on block 0, three on block 1. A VACUUM
runs before the rows go in, so that catalog reads later set no hint bits
(each would log a page image); then CHECKPOINT. Then:
  1. session A begins, inserts row 11 into stock (the first change to
     block 1 since the checkpoint: its record carries the page's image)
     and waits in pg_sleep(), its transaction open;
  2. session B inserts rows 12 and 13 in one transaction and commits;
  3. pg_buffercache_evict_relation('stock') writes block 1 to its file;
  4. session C inserts row 14;
  5. pg_ctl stop -m immediate: the crash. Session A is cut off.
With the server down, the script copies pg_control, stock's file and the
WAL from the redo point on, runs pg_controldata and pg_waldump, and tears
block 1 of stock: bytes 0-4095 as the eviction wrote them, 4096-8191 as
they were before the checkpoint, as if the eviction's write had stopped
halfway. (A crash rarely tears a page; this one is made by hand.) A copy
of the torn page is left in the data directory as torn-block-1.page so
the restarted server can compute its checksum. Then it restarts the
server, keeps the recovery's lines of the log, and reads stock's pages
from the file after the end-of-recovery checkpoint, before anything reads
the table.

Crash 2, full_page_writes off. CHECKPOINT, then rows 11 and 12 into tally
in one transaction, block 1 written by eviction, row 13, crash. The script
copies the data directory, tears block 1 of tally in the copy as above
and starts the copy on PORT + 1: its recovery fails. Then it starts the
original, whose block 1 is intact, and resets full_page_writes.

Other processes log too (the background writer's running-transactions
records); the script checks that nothing else touched a page in either
replay range and tries again, at most five times.

Writes:
  DIR/NN-*.txt                       psql, shell and log output, verbatim
                                     (log lines cut to recovery's), and
                                     tinypg's recovery of both crashes (11, 16)
  tests/fixtures/pg19_recovery.json  for each crash: pg_control, the
                                     table's file and the WAL as the crash
                                     left them, and the pages afterwards
"""

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out, psql, shell, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_recovery.json")
SETTINGS = {"autovacuum": "off", "bgwriter_lru_maxpages": "0", "checkpoint_timeout": "1d",
            "max_wal_size": "1GB", "log_timezone": "UTC", "timezone": "UTC"}
BLCKSZ = 8192
XLOG_PAGE_MAGIC = 0xD122


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def lsn_text(n):
    return f"{n >> 32:X}/{n & 0xFFFFFFFF:08X}"


def tool_output(cmd, cwd):
    """A command whose exit status may be non-zero (pg_waldump ends with an
    error at the end of the log): stdout and stderr together, as a terminal
    shows them."""
    run = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                         env={**os.environ, "TZ": "UTC"})
    return f"$ {cmd}\n{run.stdout}{run.stderr}"


def log_lines(text, first, last):
    """The lines of a server log from the first matching first to the
    first after it matching last, both kept."""
    lines = text.splitlines()
    a = next(i for i, l in enumerate(lines) if first in l)
    b = next(i for i in range(a, len(lines)) if last in lines[i])
    return "\n".join(lines[a:b + 1]) + "\n"


def wal_after_crash(data, redo, seg_size):
    """The WAL from the start of redo's page to the end of the first page
    that was never written (its header isn't a WAL page header for its
    own address): everything recovery could read, and where it stops."""
    segno = redo // seg_size
    name = f"{1:08X}{segno // (0x100000000 // seg_size):08X}{segno % (0x100000000 // seg_size):08X}"
    with open(os.path.join(data, "pg_wal", name), "rb") as f:
        seg = f.read()
    start = redo - redo % BLCKSZ
    pos = start
    while True:
        off = pos - segno * seg_size
        assert off < seg_size, "the log ran into the next segment"
        page = seg[off:off + BLCKSZ]
        magic = int.from_bytes(page[0:2], "little")
        addr = int.from_bytes(page[8:16], "little")
        pos += BLCKSZ
        if magic != XLOG_PAGE_MAGIC or addr != pos - BLCKSZ:
            break
    return start, seg[start - segno * seg_size:pos - segno * seg_size]


def check_waldump(text, table_node, kinds):
    """None if every record pg_waldump listed is one of kinds (rmgr, desc
    prefix) and every block it names is the table's; else why not."""
    for line in text.splitlines():
        m = re.match(r"rmgr: (\S+)\s.*desc: (\S+)", line)
        if not m:
            continue
        if (m.group(1), m.group(2)) not in kinds:
            return f"unexpected record: {line[:160]}"
        for rel in re.findall(r"rel \d+/\d+/(\d+)", line):
            if int(rel) != table_node:
                return f"a record touches relation {rel}: {line[:160]}"
    return None


KINDS1 = {("XLOG", "CHECKPOINT_REDO"), ("XLOG", "CHECKPOINT_ONLINE"), ("Standby", "RUNNING_XACTS"),
          ("Heap", "INSERT"), ("Transaction", "COMMIT")}


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    for ext in ("pageinspect", "pg_buffercache", "pg_walinspect"):
        psql(f"CREATE EXTENSION {ext};", echo=False)
    # functions the steps call, looked up once now so that the lookups'
    # hint bits are set (and logged) before the checkpoint, not after
    psql("CREATE TABLE stock (id int, item text) WITH (autovacuum_enabled = off);\n"
         "CREATE TABLE tally (id int, item text) WITH (autovacuum_enabled = off);\n"
         "SELECT * FROM pg_buffercache_evict_relation('stock');\n"
         "SELECT pg_sleep(0), pg_xact_status(pg_current_xact_id()), pg_reload_conf();\n"
         "SELECT * FROM heap_page_items(get_raw_page('pg_class', 0)) LIMIT 1;\n"
         "SELECT * FROM page_header(get_raw_page('pg_class', 0));\n"
         "SELECT page_checksum(get_raw_page('pg_class', 0), 0);\n"
         "SELECT * FROM pg_stat_activity LIMIT 1;\n"
         "SELECT * FROM pg_buffercache LIMIT 1;\n", echo=False)
    setup = psql("VACUUM;\n"
                 "INSERT INTO stock SELECT i, repeat(chr(64 + i), 1000) FROM generate_series(1, 10) AS i;\n"
                 "INSERT INTO tally SELECT i, repeat(chr(64 + i), 1000) FROM generate_series(1, 10) AS i;\n"
                 "CHECKPOINT;\n"
                 "SELECT pg_relation_filepath('stock') AS stock;\n"
                 "SELECT redo_lsn, checkpoint_lsn FROM pg_control_checkpoint();\n")
    path = value("SELECT pg_relation_filepath('stock');")
    node = int(value("SELECT pg_relation_filenode('stock');"))
    db = int(value("SELECT oid FROM pg_database WHERE datname = current_database();"))
    redo = value("SELECT redo_lsn FROM pg_control_checkpoint();")
    with open(os.path.join(c.data, path), "rb") as f:
        before = f.read()

    a = subprocess.Popen(["psql", "-X", "-e"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    a.stdin.write("BEGIN;\nINSERT INTO stock VALUES (11, 'never committed');\n"
                  "SELECT pg_sleep(3600);\n")
    a.stdin.close()
    for _ in range(100):
        if value("SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep';") == "1":
            break
        time.sleep(0.1)
    else:
        return "session A did not reach pg_sleep()"
    xid_a = int(value("SELECT backend_xid FROM pg_stat_activity WHERE wait_event = 'PgSleep';"))
    open_ = psql("SELECT backend_xid, state, query FROM pg_stat_activity\n"
                 "WHERE backend_xid IS NOT NULL;\n")
    commit = psql("BEGIN;\nINSERT INTO stock VALUES (12, 'committed');\n"
                  "INSERT INTO stock VALUES (13, 'committed too');\n"
                  "SELECT pg_current_xact_id() AS xid;\nCOMMIT;\n")
    xid_b = int(re.search(r"^\s*(\d+)\s*$", commit, re.M).group(1))
    evict = psql("SELECT relforknumber AS fork, relblocknumber AS block, isdirty\n"
                 "FROM pg_buffercache WHERE relfilenode = pg_relation_filenode('stock')\n"
                 "ORDER BY 1, 2;\n"
                 "SELECT * FROM pg_buffercache_evict_relation('stock');\n"
                 "SELECT lp, lp_len, t_xmin, t_field3 AS t_cid, t_ctid, lsn, checksum\n"
                 "FROM pg_read_binary_file(pg_relation_filepath('stock'), 8192, 8192) AS p,\n"
                 "     heap_page_items(p), page_header(p)\nWHERE lp > 3;\n")
    with open(os.path.join(c.data, path), "rb") as f:
        evicted = f.read()[BLCKSZ:2 * BLCKSZ]
    after_write = psql("INSERT INTO stock VALUES (14, 'after the write') RETURNING xmin;\n")
    xid_c = int(re.search(r"^\s*(\d+)\s*$", after_write, re.M).group(1))

    crash = c.stop("immediate")
    a_out, _ = a.communicate(timeout=30)
    crash += "\nsession A, meanwhile:\n" + a_out

    with open(os.path.join(c.data, "global", "pg_control"), "rb") as f:
        control = f.read()
    seg = int(re.search(r"Bytes per WAL segment:\s+(\d+)", tool_output("pg_controldata -D .", c.data)).group(1))
    wal_start, wal = wal_after_crash(c.data, lsn(redo), seg)
    controldata = tool_output("pg_controldata -D .", c.data)
    waldump = tool_output(f"pg_waldump -p pg_wal -s {redo}", c.data)
    why = check_waldump(waldump, node, KINDS1)
    if why:
        return why
    if "FPW" not in next(l for l in waldump.splitlines() if "INSERT" in l):
        return "session A's insert has no page image"
    with open(os.path.join(c.data, path), "rb") as f:
        crashed = f.read()
    torn = evicted[:4096] + before[BLCKSZ + 4096:2 * BLCKSZ]
    with open(os.path.join(c.data, path), "r+b") as f:
        f.seek(BLCKSZ)
        f.write(torn)
    with open(os.path.join(c.data, "torn-block-1.page"), "wb") as f:
        f.write(torn)
    files = before[:BLCKSZ] + torn
    assert crashed[:BLCKSZ] == before[:BLCKSZ] and crashed[BLCKSZ:] == evicted

    off = c.log_size()
    c.start()
    recovery = log_lines(c.log_since(off), "database system was interrupted",
                         "ready to accept connections")
    with open(os.path.join(c.data, path), "rb") as f:
        recovered = f.read()
    after = psql("SELECT lsn, checksum AS pd_checksum, page_checksum(p, 1) AS computed\n"
                 "FROM pg_read_binary_file(pg_relation_filepath('stock'), 8192, 8192) AS p,\n"
                 "     page_header(p);\n"
                 "SELECT lp, lp_len, t_xmin, t_field3 AS t_cid, t_ctid\n"
                 "FROM heap_page_items(pg_read_binary_file(pg_relation_filepath('stock'), 8192, 8192))\n"
                 "WHERE lp > 3;\n"
                 "SELECT checksum AS pd_checksum, page_checksum(p, 1) AS computed\n"
                 "FROM pg_read_binary_file('torn-block-1.page') AS p, page_header(p);\n"
                 f"SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                 f"FROM (VALUES ({xid_a}), ({xid_b}), ({xid_c})) AS v(x);\n"
                 "SELECT ctid, id, left(item, 15) AS item FROM stock WHERE id > 7;\n")
    crash1 = {"locator": [1663, db, node], "path": path, "redo": lsn(redo),
              "control": control.hex(), "file": files.hex(), "before": before.hex(),
              "evicted": evicted.hex(), "wal_start": wal_start, "wal": wal.hex(),
              "after": recovered.hex(), "xids": {"A": xid_a, "B": xid_b, "C": xid_c}}

    # ---- crash 2: full_page_writes off ----
    psql("ALTER SYSTEM SET full_page_writes = off;\nSELECT pg_reload_conf();\n", echo=False)
    for _ in range(50):
        if value("SHOW full_page_writes;") == "off":
            break
        time.sleep(0.1)
    path2 = value("SELECT pg_relation_filepath('tally');")
    node2 = int(value("SELECT pg_relation_filenode('tally');"))
    with open(os.path.join(c.data, path2), "rb") as f:
        before2 = f.read()
    fpw_off = psql("ALTER SYSTEM SET full_page_writes = off;\nSELECT pg_reload_conf();\n"
                   "SHOW full_page_writes;\nCHECKPOINT;\n"
                   "SELECT redo_lsn FROM pg_control_checkpoint();\n"
                   "BEGIN;\nINSERT INTO tally VALUES (11, 'one');\n"
                   "INSERT INTO tally VALUES (12, 'two');\nCOMMIT;\n"
                   "SELECT * FROM pg_buffercache_evict_relation('tally');\n"
                   "SELECT lsn FROM page_header(pg_read_binary_file(pg_relation_filepath('tally'),"
                   " 8192, 8192));\n"
                   "INSERT INTO tally VALUES (13, 'three');\n")
    redo2 = value("SELECT redo_lsn FROM pg_control_checkpoint();")
    with open(os.path.join(c.data, path2), "rb") as f:
        evicted2 = f.read()[BLCKSZ:2 * BLCKSZ]
    crash2_out = c.stop("immediate")
    with open(os.path.join(c.data, "global", "pg_control"), "rb") as f:
        control2 = f.read()
    wal_start2, wal2 = wal_after_crash(c.data, lsn(redo2), seg)
    waldump2 = tool_output(f"pg_waldump -p pg_wal -s {redo2}", c.data)
    why = check_waldump(waldump2, node2, KINDS1)
    if why:
        return "crash 2: " + why
    if "FPW" in waldump2:
        return "crash 2 logged a page image"
    with open(os.path.join(c.data, path2), "rb") as f:
        crashed2 = f.read()
    assert crashed2[BLCKSZ:] == evicted2
    torn2 = evicted2[:4096] + before2[BLCKSZ + 4096:2 * BLCKSZ]
    copy = os.path.join(c.dir, "torn-copy")
    if os.path.exists(copy):
        shutil.rmtree(copy)
    shutil.copytree(c.data, copy)
    os.chmod(copy, 0o700)
    with open(os.path.join(copy, path2), "r+b") as f:
        f.seek(BLCKSZ)
        f.write(torn2)
    copy_log = os.path.join(c.dir, "torn-copy.log")
    if os.path.exists(copy_log):
        os.remove(copy_log)
    status = c.start(data=copy, port=c.port + 1, log=copy_log, check=False)
    if status == 0:
        return "the torn copy started"
    torn_log = log_lines(c.log_since(0, copy_log), "database system was interrupted",
                         "database system is shut down")
    shutil.rmtree(copy)
    off = c.log_size()
    c.start()
    recovery2 = log_lines(c.log_since(off), "database system was interrupted",
                          "ready to accept connections")
    with open(os.path.join(c.data, path2), "rb") as f:
        recovered2 = f.read()
    after2 = psql("SELECT lp, lp_len, t_xmin, t_field3 AS t_cid, t_ctid\n"
                  "FROM heap_page_items(pg_read_binary_file(pg_relation_filepath('tally'), 8192, 8192))\n"
                  "WHERE lp > 3;\n")
    psql("ALTER SYSTEM RESET full_page_writes;\nSELECT pg_reload_conf();\n", echo=False)
    crash2 = {"locator": [1663, db, node2], "path": path2, "redo": lsn(redo2),
              "control": control2.hex(), "file": crashed2.hex(), "torn": torn2.hex(),
              "before": before2.hex(), "wal_start": wal_start2, "wal": wal2.hex(),
              "after": recovered2.hex()}
    c.stop("fast")

    fixture = {"server": "", "seg_size": seg, "columns": ["int4", "text"],
               "crash1": crash1, "crash2": crash2}
    m = re.search(r"starting (PostgreSQL .*)$", c.log_since(0), re.M)
    fixture["server"] = m.group(1)
    out.save("01-setup.txt", setup)
    out.save("02-open.txt", "session A:\nBEGIN;\nINSERT INTO stock VALUES (11, 'never committed');\n"
             "SELECT pg_sleep(3600);\n\nanother session:\n" + open_)
    out.save("03-commit.txt", commit)
    out.save("04-evict.txt", evict)
    out.save("05-after-write.txt", after_write)
    out.save("06-crash.txt", crash)
    out.save("07-controldata.txt", controldata)
    out.save("08-waldump.txt", waldump)
    out.save("09-recovery-log.txt", recovery)
    out.save("10-after.txt", after)
    out.save("12-fpw-off.txt", fpw_off + "\n" + crash2_out)
    out.save("13-waldump2.txt", waldump2)
    out.save("14-torn-copy-log.txt", torn_log)
    out.save("15-recovery2-log.txt", recovery2 + "\n" + after2)
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    out.save("11-tinypg-recover.txt", shell(
        "python3 -m tinypg recover tests/fixtures/pg19_recovery.json crash1", REPO))
    out.save("16-tinypg-recover2.txt", shell(
        "python3 -m tinypg recover tests/fixtures/pg19_recovery.json crash2", REPO))
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54322)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(args.out)
    c = Cluster(args.workdir, args.port, SETTINGS)
    for n in range(5):
        why = attempt(c, out)
        if why is None:
            print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")
            return
        print(f"attempt {n + 1}: {why}; trying again", file=sys.stderr)
        subprocess.run(["pg_ctl", "-D", c.data, "stop", "-m", "immediate"], capture_output=True)
    sys.exit("gave up after five attempts")


if __name__ == "__main__":
    main()
