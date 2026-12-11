"""Record lesson 13's evidence ("HOT updates and page pruning") from a
PostgreSQL 19 cluster of its own.

    python3 tools/record_pruning.py --out DIR --workdir SCRATCH/rec13 --port 54333

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, never touches any other server, and stops the cluster at the end.

Sessions take turns as in lessons 11 and 12, each named by a letter. W
writes, each statement a transaction of its own; A writes and rolls back;
R and S hold REPEATABLE READ snapshots; C reads; X only looks (pageinspect
and pg_walinspect). Around every statement on the table X also saves,
without showing it, the raw page and the WAL insert position, so that the
fixture has the page before and after each statement and shows which one
pruned.

A table accounts (id int PRIMARY KEY, balance int, note text) whose rows
are 736 bytes each (a 700-byte note), so that ten versions bring the
page's free space under the 10% (819 bytes) below which a read prunes it.
  02 R takes its snapshot; W inserts rows 1, 2, 3 and updates row 1's
     balance twice (HOT); S takes its snapshot; W deletes row 2, changes
     row 3's id to 30 (an indexed column: not HOT) and updates row 1
     three times more; A updates row 1 and rolls back. The page is full.
  03 C reads (a sequential scan, EXPLAIN shows) with R and S open:
     nothing is pruned.
  04 R commits; C reads, and still prunes nothing (its snapshot has the
     same xmin as in 03, so its backend doesn't recompute its horizon); D,
     a new session, reads: a prune up to S's snapshot.
  05 S commits; W updates row 1, into the line pointer the prune freed,
     and inserts rows 4 and 5; C reads: the rest is pruned.
  06 the index still points at the chains' first line pointers; an index
     scan follows them.
  07 the WAL records of the statements that pruned (found among all the
     run's Heap2 records on the table's file, by the WAL positions saved
     around each statement).
  09 how each transaction ended.

Also saved: the cluster's oldest xid (pg_control_checkpoint()), the
index's entries, and the index scan's rows.

Writes:
  DIR/NN-*.txt                       the sessions' statements and psql's
                                     output, and tinypg's replay (08)
  tests/fixtures/pg19_pruning.json   every statement with its session and
                                     result, the page and the WAL position
                                     around it, the WAL records of the
                                     prunes, and the transactions' statuses
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_pruning.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}

READ = "SELECT pg_current_snapshot(), array_agg(id || ':' || balance) AS visible FROM accounts;"
ITEMS = ("SELECT lp, CASE lp_flags WHEN 0 THEN 'unused' WHEN 1 THEN 'normal'\n"
         "                WHEN 2 THEN 'redirect' ELSE 'dead' END AS state,\n"
         "       lp_off AS off, lp_len AS len, t_xmin AS xmin, t_xmax AS xmax, t_ctid AS ctid,\n"
         "       array_to_string(array(SELECT replace(f, 'HEAP_', '') FROM unnest(raw_flags) f\n"
         "         WHERE f NOT IN ('HEAP_HASVARWIDTH', 'HEAP_UPDATED')), ' ') AS flags\n"
         "FROM heap_page_items(get_raw_page('accounts', 0))\n"
         "     LEFT JOIN LATERAL heap_tuple_infomask_flags(t_infomask, t_infomask2) ON true\n"
         "ORDER BY lp;")
HEADER = ("SELECT lower, upper, upper - lower AS free, prune_xid, flags\n"
          "FROM page_header(get_raw_page('accounts', 0));")
RAW = ("SELECT CASE WHEN pg_relation_size('accounts') > 0"
       " THEN encode(get_raw_page('accounts', 0), 'hex') ELSE '-' END;")
LSN = "SELECT pg_current_wal_insert_lsn();"
NOTE = "repeat('x', 700)"


def cells(text):
    lines = text.splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("-") and set(l) <= set("-+"))
    return [c.strip() for c in lines[i + 1].split("|")]


def rows(text):
    """Every row of psql's aligned output, as lists of cells."""
    lines = text.splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("-") and set(l) <= set("-+"))
    out = []
    for line in lines[i + 1:]:
        if line.startswith("("):
            break
        out.append([c.strip() for c in line.split("|")])
    return out


def lsn_text(x):
    return f"{x >> 32:X}/{x & 0xFFFFFFFF:08X}"


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


class Recording:
    def __init__(self, out):
        self.out = out
        self.log = []
        self.events = []
        self.sessions = {}

    def session(self, name):
        if name not in self.sessions:
            self.sessions[name] = Live(name, self.log)
        return self.sessions[name]

    def hidden(self, name, sql):
        return self.session(name).run(sql, shown=False).splitlines()[2].strip()

    def run(self, name, do, sql, table=True, **extra):
        """A statement in session name. With table, X saves the page and the
        WAL position before and after it."""
        ev = {"s": name, "do": do, "sql": sql, **extra}
        if table:
            ev["before"], ev["lsn_before"] = self.hidden("X", RAW), lsn(self.hidden("X", LSN))
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        if do == "write":
            m = re.search(r"^\s*(\d+)\s*$", text, re.M)
            ev["xid"] = int(m.group(1))
        if do in ("read", "snapshot"):
            ev["snapshot"] = cells(text)[0]
        if do == "read":
            ev["visible"] = cells(text)[1].strip("{}").split(",")
        if do == "index read":
            ev["rows"] = rows(text)
        if table:
            ev["after"], ev["lsn_after"] = self.hidden("X", RAW), lsn(self.hidden("X", LSN))
        self.events.append(ev)
        return text

    def look(self, sql):
        return self.session("X").run(sql)

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def write(r, name, sql):
    return r.run(name, "write", sql + " RETURNING pg_current_xact_id();")


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.look("CREATE EXTENSION pageinspect;\nCREATE EXTENSION pg_walinspect;")
    r.log.clear()
    r.run("W", "none", "CREATE TABLE accounts (id int PRIMARY KEY, balance int, note text)\n"
          "WITH (autovacuum_enabled = off);", table=False)
    r.save("01-setup.txt")

    r.run("R", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;", table=False)
    r.run("R", "snapshot", "SELECT pg_current_snapshot();", table=False)
    for i in (1, 2, 3):
        write(r, "W", f"INSERT INTO accounts VALUES ({i}, 100, {NOTE})")
    for _ in range(2):
        write(r, "W", "UPDATE accounts SET balance = balance + 1 WHERE id = 1")
    r.run("S", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;", table=False)
    r.run("S", "snapshot", "SELECT pg_current_snapshot();", table=False)
    write(r, "W", "DELETE FROM accounts WHERE id = 2")
    write(r, "W", "UPDATE accounts SET id = 30 WHERE id = 3")
    for _ in range(3):
        write(r, "W", "UPDATE accounts SET balance = balance + 1 WHERE id = 1")
    r.run("A", "begin", "BEGIN;", table=False)
    write(r, "A", "UPDATE accounts SET balance = 0 WHERE id = 1")
    r.run("A", "rollback", "ROLLBACK;")
    r.look(ITEMS)
    r.look(HEADER)
    r.save("02-full-page.txt")

    r.run("C", "none", "EXPLAIN (COSTS OFF) " + READ, table=False)
    r.run("C", "read", READ)
    r.look(HEADER)
    r.save("03-held-back.txt")

    r.run("R", "commit", "COMMIT;", table=False)
    r.run("C", "read", READ)
    r.look(HEADER)
    r.run("D", "read", READ)
    r.look(ITEMS)
    r.look(HEADER)
    r.save("04-first-prune.txt")

    r.run("S", "commit", "COMMIT;", table=False)
    write(r, "W", "UPDATE accounts SET balance = balance + 1 WHERE id = 1")
    for i in (4, 5):
        write(r, "W", f"INSERT INTO accounts VALUES ({i}, 100, {NOTE})")
    r.look(ITEMS)
    r.look(HEADER)
    r.run("C", "read", READ)
    r.look(ITEMS)
    r.look(HEADER)
    r.save("05-second-prune.txt")

    index = r.look("SELECT itemoffset, ctid, data FROM bt_page_items('accounts_pkey', 1);")
    r.run("C", "none", "SET enable_seqscan = off;\nSET enable_bitmapscan = off;", table=False)
    r.run("C", "none", "EXPLAIN (COSTS OFF) SELECT ctid, id, balance FROM accounts"
          " WHERE id IN (1, 30);", table=False)
    r.run("C", "index read", "SELECT ctid, id, balance FROM accounts WHERE id IN (1, 30);")
    r.save("06-index.txt")

    # every Heap2 record of the run, to tell which statements pruned; the
    # WAL is flushed first, since pg_walinspect reads only flushed WAL
    r.hidden("X", "SELECT pg_logical_emit_message(false, 'pgi', 'flush', true);")
    start = min(ev["lsn_before"] for ev in r.events if "lsn_before" in ev)
    recs = r.session("X").run(
        "SELECT start_lsn, record_type, description FROM pg_get_wal_block_info("
        f"'{lsn_text(start)}', pg_current_wal_flush_lsn())"
        " WHERE resource_manager = 'Heap2'"
        " AND relfilenode = pg_relation_filenode('accounts');", shown=False)
    heap2 = [[c.strip() for c in l.split("|")] for l in recs.splitlines()[2:]
             if l.count("|") == 2]
    for ev in r.events:
        if "lsn_before" in ev:
            ev["heap2"] = [[t, d] for at, t, d in heap2
                           if ev["lsn_before"] <= lsn(at) < ev["lsn_after"]]
    pruned = [ev for ev in r.events if ev.get("heap2")]
    for ev in pruned:
        r.look("SELECT record_type, description\nFROM pg_get_wal_block_info("
               f"'{lsn_text(ev['lsn_before'])}', '{lsn_text(ev['lsn_after'])}')\n"
               "WHERE resource_manager = 'Heap2'\n"
               "  AND relfilenode = pg_relation_filenode('accounts');")
    r.save("07-prune-records.txt")

    xids = sorted({ev["xid"] for ev in r.events if ev.get("xid")})
    status = r.look("SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                    f"FROM (VALUES {', '.join(f'({x})' for x in xids)}) AS v(x);")
    r.save("09-status.txt")
    for s in r.sessions.values():
        s.close()
    fixture = {
        "server": value("SELECT version();"), "events": r.events,
        "oldest_xid": int(value("SELECT oldest_xid FROM pg_control_checkpoint();")),
        "index": [[ctid, int.from_bytes(bytes.fromhex(data.replace(" ", ""))[:4], "little")]
                  for _, ctid, data in rows(index)],
        "status": {int(x): v for x, v in re.findall(r"^\s*(\d+)\s*\|\s*(\w[\w ]*?)\s*$",
                                                   status, re.M)},
        "relfilenode": int(value("SELECT pg_relation_filenode('accounts');")),
    }
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "pruning",
                          "tests/fixtures/pg19_pruning.json"], cwd=REPO,
                         capture_output=True, text=True)
    out.save("08-tinypg-pruning.txt",
             f"$ python3 -m tinypg pruning tests/fixtures/pg19_pruning.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 08"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54333)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(args.out)
    c = Cluster(args.workdir, args.port, SETTINGS)
    try:
        why = attempt(c, out)
    except BaseException:
        subprocess.run(["pg_ctl", "-D", c.data, "stop", "-m", "immediate"],
                       capture_output=True)
        raise
    if why:
        sys.exit(why)
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
