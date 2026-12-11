"""Record lesson 14's evidence ("VACUUM: removing dead tuples") from a
PostgreSQL 19 cluster of its own.

    python3 tools/record_vacuum.py --out DIR --workdir SCRATCH/rec14 --port 54351

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, never touches any other server, and stops the cluster at the end.

Sessions take turns as in lessons 11 to 13, each named by a letter. W
writes, each statement a transaction of its own; A inserts and rolls back;
H holds a REPEATABLE READ snapshot; V runs VACUUM; X only looks
(pageinspect, pg_visibility, pg_walinspect), through two SQL functions it defines first (HELPERS
below): items(), a heap page's line pointers, and entries(), an index leaf
page's entries with their keys. Around each VACUUM, X saves
without showing it the heap page, the index's entries and the WAL insert
position, for the fixture.

A table accounts (id int PRIMARY KEY, balance int, note text) of 20 rows
of 240 bytes, all on block 0:
  02 W deletes rows 3 and 4, changes row 12's id to 112 (not HOT),
     updates row 15's balance (HOT); A inserts row 21 and rolls back; H
     takes its snapshot; W deletes row 9. X shows the page and the index.
  03 VACUUM (VERBOSE): row 9's deleter is not older than H's snapshot.
  04 the page, the index and the visibility map after it.
  05 its WAL records on the table and the index.
  06 H commits; VACUUM again; the page, the index and the map.
  07 its WAL records.
  08 a 100-page table ledger with one row deleted: VACUUM bypasses the
     index scan, and the dead line pointer stays.
  09 tinypg's replay (python3 -m tinypg vacuum on the fixture).
  10 how each transaction ended.

VACUUM (VERBOSE)'s lines about read and write rates, buffer usage and
system usage are left out of the outputs: they vary from run to run.

Writes:
  DIR/NN-*.txt                      the sessions' statements and psql's
                                    output, and tinypg's replay (09)
  tests/fixtures/pg19_vacuum.json   every statement with its session and
                                    result; around each VACUUM the page,
                                    the index entries and the WAL records;
                                    the transactions' statuses
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_vacuum.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}
NOISE = ("avg read rate:", "buffer usage:", "system usage:")

# Two helpers X defines before anything is shown: a heap page's line
# pointers with their tuples' xmin, xmax, t_ctid and the flags that say
# how a version was replaced (not the hint bits), and an index leaf page's
# entries with their int4 keys.
HELPERS = """CREATE FUNCTION items(rel text, blk int)
RETURNS TABLE (lp smallint, state text, xmin xid, xmax xid, ctid tid, flags text)
LANGUAGE sql AS $$
  SELECT lp, CASE lp_flags WHEN 0 THEN 'unused' WHEN 1 THEN 'normal'
                 WHEN 2 THEN 'redirect to ' || lp_off ELSE 'dead' END,
         t_xmin, t_xmax, t_ctid,
         array_to_string(array(SELECT replace(f, 'HEAP_', '') FROM unnest(raw_flags) f
           WHERE f IN ('HEAP_KEYS_UPDATED', 'HEAP_HOT_UPDATED', 'HEAP_ONLY_TUPLE')), ' ')
  FROM heap_page_items(get_raw_page(rel, blk))
       LEFT JOIN LATERAL heap_tuple_infomask_flags(t_infomask, t_infomask2) ON true
  ORDER BY lp $$;
CREATE FUNCTION entries(idx text, blk int)
RETURNS TABLE (pos smallint, ctid tid, key int)
LANGUAGE sql AS $$
  SELECT itemoffset, ctid, get_byte(b, 0) | (get_byte(b, 1) << 8)
                           | (get_byte(b, 2) << 16) | (get_byte(b, 3) << 24)
  FROM bt_page_items(idx, blk), decode(replace(data, ' ', ''), 'hex') AS b
  ORDER BY itemoffset $$;"""
ITEMS = "SELECT * FROM items('accounts', 0) WHERE xmax <> '0' OR lp > 20;"
CHANGED = "SELECT * FROM items('accounts', 0) WHERE state <> 'normal' OR xmax <> '0';"
HEADER = ("SELECT lower, upper, prune_xid, flags\n"
          "FROM page_header(get_raw_page('accounts', 0));")
INDEX = "SELECT * FROM entries('accounts_pkey', 1);"
ENTRY_COUNT = "SELECT count(*) AS entries FROM bt_page_items('accounts_pkey', 1);"
VM = "SELECT * FROM pg_visibility_map('accounts');"
RAW = "SELECT encode(get_raw_page('accounts', 0), 'hex');"
RAW_INDEX = "SELECT ctid, data FROM bt_page_items('accounts_pkey', 1);"
LSN = "SELECT pg_current_wal_insert_lsn();"
NOTE = "repeat('x', 200)"
VACUUM = "VACUUM (VERBOSE, PROCESS_TOAST false) accounts;"


def lsn_text(x):
    return f"{x >> 32:X}/{x & 0xFFFFFFFF:08X}"


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def quiet(text):
    """VACUUM (VERBOSE)'s report without the lines that vary between runs."""
    return "".join(l for l in text.splitlines(True) if not l.startswith(NOISE))


def unaligned(text):
    """The rows of a hidden query: psql's unaligned output, a list of cells."""
    return [l.split("|") for l in text.splitlines() if l]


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

    def hidden(self, sql):
        """A query in X whose output stays out of the record: its rows,
        unaligned."""
        x = self.session("X")
        x.run("\\pset format unaligned\n\\pset tuples_only on", shown=False)
        text = x.run(sql, shown=False)
        x.run("\\pset format aligned\n\\pset tuples_only off", shown=False)
        return unaligned(text)

    def run(self, name, do, sql, **extra):
        ev = {"s": name, "do": do, "sql": sql, **extra}
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        if do == "write":
            ev["xid"] = int(re.search(r"^\s*(\d+)\s*(\||$)", text, re.M).group(1))
        if do == "snapshot":
            ev["snapshot"] = re.search(r"^ (\d+:\d+:[\d,]*)", text, re.M).group(1)
        self.events.append(ev)
        return text

    def vacuum(self, name, table, sql):
        """VACUUM in session name, with what X saves around it."""
        ev = {"s": name, "do": "vacuum", "sql": sql, "table": table}
        if table == "accounts":
            ev["before"] = self.hidden(RAW)[0][0]
            ev["index_before"] = self.hidden(RAW_INDEX)
        ev["lsn_before"] = lsn(self.hidden(LSN)[0][0])
        s = self.session(name)
        text = s.run(sql, shown=False)
        assert "ERROR" not in text, text
        self.log.append(f"{name}=> {sql}\n" + quiet(text))
        ev["verbose"] = quiet(text)
        ev["lsn_after"] = lsn(self.hidden(LSN)[0][0])
        if table == "accounts":
            ev["after"] = self.hidden(RAW)[0][0]
            ev["index_after"] = self.hidden(RAW_INDEX)
        self.events.append(ev)
        return ev

    def look(self, sql):
        return self.session("X").run(sql)

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def write(r, name, sql):
    return r.run(name, "write", sql + " RETURNING pg_current_xact_id();")


def wal(r, ev):
    """The vacuum's WAL records on the table, its index and its map, as X
    shows them; and the same rows, unaligned, for the fixture."""
    r.hidden("SELECT pg_logical_emit_message(false, 'pgi', 'flush', true);")
    sql = ("SELECT start_lsn, CASE relfilenode WHEN pg_relation_filenode('accounts')\n"
           "         THEN 'accounts' ELSE 'accounts_pkey' END\n"
           "         || CASE relforknumber WHEN 1 THEN '_fsm' WHEN 2 THEN '_vm' ELSE '' END AS rel,\n"
           "       relblocknumber AS blk, record_type, description\n"
           f"FROM pg_get_wal_block_info('{lsn_text(ev['lsn_before'])}', "
           f"'{lsn_text(ev['lsn_after'])}')\n"
           "WHERE relfilenode IN (pg_relation_filenode('accounts'),\n"
           "                      pg_relation_filenode('accounts_pkey'))\n"
           "ORDER BY start_lsn, block_id;")
    r.look(sql)
    ev["wal"] = r.hidden(sql.replace("start_lsn, CASE", "start_lsn::text, CASE"))


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.look("CREATE EXTENSION pageinspect;\nCREATE EXTENSION pg_visibility;\n"
           "CREATE EXTENSION pg_walinspect;")
    r.look(HELPERS)
    r.log.clear()
    r.run("W", "none", "CREATE TABLE accounts (id int PRIMARY KEY, balance int, note text)\n"
          "WITH (autovacuum_enabled = off);")
    r.run("W", "write", "WITH new AS (\n"
          f"  INSERT INTO accounts SELECT i, 100, {NOTE} FROM generate_series(1, 20) i\n"
          "  RETURNING pg_current_xact_id() AS xid)\n"
          "SELECT xid, count(*) FROM new GROUP BY xid;")
    r.save("01-setup.txt")

    write(r, "W", "DELETE FROM accounts WHERE id IN (3, 4)")
    write(r, "W", "UPDATE accounts SET id = 112 WHERE id = 12")
    write(r, "W", "UPDATE accounts SET balance = balance + 1 WHERE id = 15")
    r.run("A", "begin", "BEGIN;")
    write(r, "A", f"INSERT INTO accounts VALUES (21, 100, {NOTE})")
    r.run("A", "rollback", "ROLLBACK;")
    r.run("H", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;")
    r.run("H", "snapshot", "SELECT pg_current_snapshot();")
    write(r, "W", "DELETE FROM accounts WHERE id = 9")
    r.look(ITEMS)
    r.look(INDEX)
    r.save("02-dead.txt")

    v1 = r.vacuum("V", "accounts", VACUUM)
    r.save("03-vacuum1.txt")
    r.look(CHANGED)
    r.look(HEADER)
    r.look(ENTRY_COUNT)
    r.look(VM)
    r.save("04-after1.txt")
    wal(r, v1)
    r.save("05-wal1.txt")

    r.run("H", "commit", "COMMIT;")
    v2 = r.vacuum("V", "accounts", VACUUM)
    r.look(CHANGED)
    r.look(HEADER)
    r.look(ENTRY_COUNT)
    r.look(VM)
    r.save("06-vacuum2.txt")
    wal(r, v2)
    r.save("07-wal2.txt")

    r.run("W", "write", "BEGIN;\n"
          "CREATE TABLE ledger (id int PRIMARY KEY, note text) WITH (autovacuum_enabled = off);\n"
          f"INSERT INTO ledger SELECT i, {NOTE} FROM generate_series(1, 3400) i;\n"
          "SELECT pg_current_xact_id();\n"
          "COMMIT;")
    where = r.run("W", "none", "SELECT pg_relation_size('ledger') / 8192 AS pages,\n"
                  "       (SELECT ctid FROM ledger WHERE id = 1000) AS row_1000;")
    assert re.search(r"100 \| \(29,14\)", where), where
    write(r, "W", "DELETE FROM ledger WHERE id = 1000")
    r.vacuum("V", "ledger", "VACUUM (VERBOSE, PROCESS_TOAST false) ledger;")
    r.look("SELECT * FROM items('ledger', 29) WHERE lp BETWEEN 13 AND 15;")
    r.look("SELECT count(*) AS entries_for_29_14\n"
           "FROM bt_multi_page_stats('ledger_pkey', 1, -1) s,\n"
           "     LATERAL bt_page_items('ledger_pkey', s.blkno) i\n"
           "WHERE s.type = 'l' AND i.ctid = '(29,14)';")
    r.save("08-bypass.txt")

    xids = sorted({ev["xid"] for ev in r.events if ev.get("xid")})
    status = r.look("SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                    f"FROM (VALUES {', '.join(f'({x})' for x in xids)}) AS v(x);")
    r.save("10-status.txt")
    for s in r.sessions.values():
        s.close()
    fixture = {
        "server": value("SELECT version();"), "events": r.events,
        "oldest_xid": int(value("SELECT oldest_xid FROM pg_control_checkpoint();")),
        "status": {int(x): v for x, v in re.findall(r"^\s*(\d+)\s*\|\s*(\w[\w ]*?)\s*$",
                                                   status, re.M)},
    }
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "vacuum",
                          "tests/fixtures/pg19_vacuum.json"], cwd=REPO,
                         capture_output=True, text=True)
    out.save("09-tinypg-vacuum.txt",
             f"$ python3 -m tinypg vacuum tests/fixtures/pg19_vacuum.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 09"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54351)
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
