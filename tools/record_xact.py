"""Record lesson 9's evidence ("Transaction IDs and the commit log") from a
PostgreSQL 19 cluster of its own.

    python3 tools/record_xact.py --out DIR --workdir SCRATCH/rec9 --port 54323

Needs initdb, pg_ctl, psql and pg_waldump of PostgreSQL 19 on PATH (or
--bindir), and xxd. It deletes WORKDIR, runs initdb there (data checksums,
C locale, UTF8) and starts the cluster on PORT, listening on a socket in
WORKDIR only, with autovacuum off (an autovacuum worker would take xids of
its own), a checkpoint only when asked for, and logs in UTC. It never
touches any other server. At the end it stops the cluster and leaves
WORKDIR for inspection.

Part 1, one page of the commit log. A table, items (id int), and a
CHECKPOINT; the script copies pg_xact/0000. Then:
  1. a transaction reads, then inserts, asking after each step whether it
     has an xid yet; it commits;
  2. a transaction inserts and rolls back;
  3. session A inserts and waits in pg_sleep(), its transaction open;
  4. a transaction with two savepoints: an insert at the top, one under
     savepoint a, one under savepoint b, then ROLLBACK TO b, RELEASE a and
     COMMIT;
  5. pg_xact_status() of each xid, and CHECKPOINT, which writes the
     commit log's dirty page to pg_xact/0000; the script prints the bytes
     that hold these xids with xxd -b;
  6. session A is terminated with pg_terminate_backend(), and another
     CHECKPOINT; xxd again;
  7. pg_waldump lists the Transaction records from the first checkpoint's
     redo point.
The script copies pg_xact/0000 after each checkpoint and the WAL between
the first redo point and the last checkpoint record.

Part 2, the next page. The script takes xids with SELECT
pg_current_xact_id(), one transaction each, until the next xid is 32766,
then CHECKPOINT and a copy of pg_xact/0000. Four transactions take xids
32766 to 32769, committing and rolling back in turn; xid 32768 is the
first of the commit log's page 1. CHECKPOINT again, ls -l and pg_waldump
of the CLOG and Transaction records.

Writes:
  DIR/NN-*.txt                    psql and shell output, verbatim, and
                                  tinypg reading the same files (10, 13)
  tests/fixtures/pg19_xact.json   for each part: pg_xact/0000 at each
                                  checkpoint, the WAL in between, and the
                                  xids each step got
"""

import argparse
import json
import os
import re
import subprocess
import sys
import time

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out, psql, shell, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_xact.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "max_wal_size": "1GB",
            "log_timezone": "UTC", "timezone": "UTC"}
BLCKSZ = 8192


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def wal_between(data, start, end, seg_size):
    """The WAL pages from start's page to end's page, inclusive, from one
    segment file."""
    segno = start // seg_size
    assert end // seg_size == segno, "the range spans two segments"
    name = f"{1:08X}{segno // (0x100000000 // seg_size):08X}{segno % (0x100000000 // seg_size):08X}"
    with open(os.path.join(data, "pg_wal", name), "rb") as f:
        seg = f.read()
    a = start - start % BLCKSZ
    b = end - end % BLCKSZ + BLCKSZ
    return a, seg[a - segno * seg_size:b - segno * seg_size]


def tool_output(cmd, cwd):
    run = subprocess.run(cmd, shell=True, cwd=cwd, capture_output=True, text=True,
                         env={**os.environ, "TZ": "UTC"})
    return f"$ {cmd}\n{run.stdout}{run.stderr}"


def first_int(text):
    return int(re.search(r"^\s*(\d+)\s*$", text, re.M).group(1))


def ints(text):
    return [int(x) for x in re.findall(r"^\s*(\d+)\s*$", text, re.M)]


def pg_xact(data):
    with open(os.path.join(data, "pg_xact", "0000"), "rb") as f:
        return f.read()


def checkpoint():
    """CHECKPOINT; its redo point and record, as pg_control_checkpoint() says."""
    psql("CHECKPOINT;", echo=False)
    redo, ck = value("SELECT redo_lsn || ' ' || checkpoint_lsn FROM pg_control_checkpoint();").split()
    return lsn(redo), lsn(ck)


def xxd(data, xids):
    lo, hi = min(xids) // 4, max(xids) // 4
    return shell(f"xxd -b -s {lo} -l {hi - lo + 1} pg_xact/0000", data)


def part1(c, out, seg):
    psql("CREATE TABLE items (id int) WITH (autovacuum_enabled = off);\n"
         "SELECT pg_sleep(0), pg_xact_status(pg_current_xact_id()), pg_terminate_backend(0);\n"
         "SELECT * FROM pg_stat_activity LIMIT 1;\n", echo=False)
    setup = psql("CHECKPOINT;\n"
                 "SELECT next_xid, redo_lsn FROM pg_control_checkpoint();\n")
    redo = lsn(value("SELECT redo_lsn FROM pg_control_checkpoint();"))
    before = pg_xact(c.data)

    lazy = psql("BEGIN;\n"
                "SELECT pg_current_xact_id_if_assigned();\n"
                "SELECT count(*) FROM items;\n"
                "SELECT pg_current_xact_id_if_assigned();\n"
                "INSERT INTO items VALUES (1) RETURNING xmin;\n"
                "SELECT pg_current_xact_id_if_assigned();\n"
                "COMMIT;\n")
    x_commit = ints(lazy)[-1]
    rollback = psql("BEGIN;\nINSERT INTO items VALUES (2) RETURNING xmin;\nROLLBACK;\n")
    x_rollback = first_int(rollback)

    a = subprocess.Popen(["psql", "-X", "-e"], stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                         stderr=subprocess.STDOUT, text=True)
    a.stdin.write("BEGIN;\nINSERT INTO items VALUES (3) RETURNING xmin;\n"
                  "SELECT pg_sleep(3600);\n")
    a.stdin.close()
    for _ in range(100):
        if value("SELECT count(*) FROM pg_stat_activity WHERE wait_event = 'PgSleep';") == "1":
            break
        time.sleep(0.1)
    else:
        return "session A did not reach pg_sleep()"
    open_ = psql("SELECT backend_xid, state, query FROM pg_stat_activity\n"
                 "WHERE backend_xid IS NOT NULL;\n")
    x_open = int(re.search(r"^\s*(\d+)\s*\|", open_, re.M).group(1))

    sp = psql("BEGIN;\n"
              "INSERT INTO items VALUES (4) RETURNING xmin;\n"
              "SAVEPOINT a;\n"
              "INSERT INTO items VALUES (5) RETURNING xmin;\n"
              "SAVEPOINT b;\n"
              "INSERT INTO items VALUES (6) RETURNING xmin;\n"
              "ROLLBACK TO b;\n"
              "RELEASE a;\n"
              "COMMIT;\n")
    x_top, x_a, x_b = ints(sp)
    xids = [x_commit, x_rollback, x_open, x_top, x_a, x_b]
    if xids != list(range(x_commit, x_commit + 6)):
        return f"xids not consecutive: {xids}"

    values = ", ".join(f"({x})" for x in xids)
    status = psql("SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                  f"FROM (VALUES {values}) AS v(x);\n"
                  "SELECT xmin, id FROM items;\n")
    dump1 = psql("CHECKPOINT;\n")
    mid = pg_xact(c.data)
    dump1 += xxd(c.data, xids)

    term = psql("SELECT pg_terminate_backend(pid) FROM pg_stat_activity\n"
                "WHERE wait_event = 'PgSleep';\n")
    a_out, _ = a.communicate(timeout=30)
    term += "\nsession A:\n" + a_out + "\n"
    for _ in range(100):
        if value(f"SELECT pg_xact_status('{x_open}'::xid8);") == "aborted":
            break
        time.sleep(0.1)
    term += psql(f"SELECT pg_xact_status('{x_open}'::xid8);\nCHECKPOINT;\n")
    ck = lsn(value("SELECT checkpoint_lsn FROM pg_control_checkpoint();"))
    after = pg_xact(c.data)
    term += xxd(c.data, xids)
    wal_start, wal = wal_between(c.data, redo, ck, seg)
    end = value("SELECT pg_current_wal_insert_lsn();")
    waldump = tool_output(f"pg_waldump -p pg_wal -s {redo >> 32:X}/{redo & 0xFFFFFFFF:08X}"
                          f" -e {end} -r Transaction", c.data)
    out.save("01-setup.txt", setup)
    out.save("02-lazy.txt", lazy)
    out.save("03-rollback.txt", rollback)
    out.save("04-open.txt", "session A:\nBEGIN;\nINSERT INTO items VALUES (3) RETURNING xmin;\n"
             "SELECT pg_sleep(3600);\n\nanother session:\n" + open_)
    out.save("05-savepoints.txt", sp)
    out.save("06-status.txt", status)
    out.save("07-xxd.txt", dump1)
    out.save("08-terminate.txt", term)
    out.save("09-waldump.txt", waldump)
    return {"redo": redo, "end": ck, "before": before.hex(), "mid": mid.hex(),
            "after": after.hex(), "wal_start": wal_start, "wal": wal.hex(),
            "xids": dict(zip(("commit", "rollback", "open", "top", "a", "b"), xids))}


def part2(c, out, seg):
    nxt = int(value("SELECT pg_current_xact_id();"))
    take = 32765 - nxt
    if take < 0:
        return "already past xid 32766"
    subprocess.run(["psql", "-X", "-q", "-o", "/dev/null"], check=True, text=True,
                   input="SELECT pg_current_xact_id();\n" * take)
    redo, _ = checkpoint()
    before = pg_xact(c.data)
    shown = psql("SELECT next_xid FROM pg_control_checkpoint();\n") + \
        shell("wc -c pg_xact/*", c.data)
    four = psql("BEGIN;\nINSERT INTO items VALUES (7) RETURNING xmin;\nCOMMIT;\n"
                "BEGIN;\nINSERT INTO items VALUES (8) RETURNING xmin;\nROLLBACK;\n"
                "BEGIN;\nINSERT INTO items VALUES (9) RETURNING xmin;\nCOMMIT;\n"
                "BEGIN;\nINSERT INTO items VALUES (10) RETURNING xmin;\nROLLBACK;\n")
    xids = ints(four)
    if xids != [32766, 32767, 32768, 32769]:
        return f"part 2 got xids {xids}"
    four += psql("CHECKPOINT;\n")
    ck = lsn(value("SELECT checkpoint_lsn FROM pg_control_checkpoint();"))
    after = pg_xact(c.data)
    four += shell("wc -c pg_xact/*", c.data)
    four += shell("xxd -b -s 8191 -l 2 pg_xact/0000", c.data)
    wal_start, wal = wal_between(c.data, redo, ck, seg)
    waldump = tool_output(f"pg_waldump -p pg_wal -s {redo >> 32:X}/{redo & 0xFFFFFFFF:08X}"
                          f" -e {ck >> 32:X}/{ck & 0xFFFFFFFF:08X} -r CLOG -r Transaction", c.data)
    out.save("11-next-page.txt", f"(the script has taken xids {nxt} to 32765, one transaction"
             " each)\n" + shown + four)
    out.save("12-waldump2.txt", waldump)
    return {"redo": redo, "end": ck, "before": before.hex(), "after": after.hex(),
            "wal_start": wal_start, "wal": wal.hex(), "xids": xids, "taken_from": nxt}


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    seg = 16 * 1024 * 1024
    p1 = part1(c, out, seg)
    if isinstance(p1, str):
        return p1
    p2 = part2(c, out, seg)
    if isinstance(p2, str):
        return p2
    server = value("SELECT version();")
    with open(FIXTURE, "w") as f:
        json.dump({"server": server, "seg_size": seg, "part1": p1, "part2": p2}, f)
        f.write("\n")
    c.stop()
    for n, args in (("10-tinypg-clog.txt", "part1"), ("13-tinypg-clog2.txt", "part2")):
        run = subprocess.run([sys.executable, "-m", "tinypg", "clog", "tests/fixtures/pg19_xact.json",
                              args], cwd=REPO, capture_output=True, text=True, check=True)
        out.save(n, f"$ python3 -m tinypg clog tests/fixtures/pg19_xact.json {args}\n{run.stdout}")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54323)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(args.out)
    c = Cluster(args.workdir, args.port, SETTINGS)
    for n in range(3):
        why = attempt(c, out)
        if why is None:
            print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")
            return
        print(f"attempt {n + 1}: {why}; trying again", file=sys.stderr)
        subprocess.run(["pg_ctl", "-D", c.data, "stop", "-m", "immediate"], capture_output=True)
    sys.exit("gave up after three attempts")


if __name__ == "__main__":
    main()
