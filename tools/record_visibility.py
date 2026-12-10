"""Record lesson 12's evidence ("Visibility rules and hint bits") from a
PostgreSQL 19 cluster of its own.

    python3 tools/record_visibility.py --out DIR --workdir SCRATCH/rec12 --port 54332

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only, autovacuum off,
and the WAL writer waking only every 10 seconds (wal_writer_delay = 10s,
the most it allows), so that an asynchronous commit stays unflushed for the
few statements that follow it. It never touches any other server, and
stops the cluster at the end.

Sessions take turns as in lesson 11, each named by a letter. X only looks:
the page's line pointers and hint bits through pageinspect, and, without
showing it, a copy of the raw page before and after every read of the
table. A table items (id int); row N is line pointer N.
  02 C inserts row 1; R begins REPEATABLE READ and takes its snapshot; T
     inserts row 2; U inserts row 3 and rolls back; A inserts row 4 and
     stays open;
  03 R reads, C reads, R reads again;
  04 A inserts row 5 in a WITH clause whose SELECT reads the table, then
     reads again; commits;
  05 G deletes row 4 in a WITH clause, reads, and rolls back; D deletes
     row 1 and commits; E deletes row 2 and stays open; C reads, and X
     shows the flags;
  06 E commits; H inserts row 6 with synchronous_commit off; X shows how
     far the WAL is flushed; C reads; CHECKPOINT; C reads again, and X shows
     the buffer dirty and the WAL record the read wrote.
Every read returns pg_current_snapshot() with the ids it saw.

Writes:
  DIR/NN-*.txt                         the sessions' statements and psql's
                                       output, and tinypg's replay (07)
  tests/fixtures/pg19_visibility.json  every statement with its session and
                                       result, the raw page around each
                                       read, the transactions' statuses, and
                                       the WAL facts the last read needs
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_visibility.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC", "wal_writer_delay": "10s"}

READ = "SELECT pg_current_snapshot(), array_agg(id ORDER BY id) AS visible FROM items;"
ITEMS = ("SELECT lp, t_xmin AS xmin, t_xmax AS xmax, t_field3 AS cid,\n"
         "       replace(array_to_string(raw_flags, ' '), 'HEAP_', '') AS flags\n"
         "FROM heap_page_items(get_raw_page('items', 0)),\n"
         "     heap_tuple_infomask_flags(t_infomask, t_infomask2)\nORDER BY lp;")
RAW = "SELECT encode(get_raw_page('items', 0), 'hex');"


def cells(text):
    lines = text.splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("-") and set(l) <= set("-+"))
    return [c.strip() for c in lines[i + 1].split("|")]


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

    def raw(self):
        return self.session("X").run(RAW, shown=False).splitlines()[2].strip()

    def hidden(self, name, sql):
        return self.session(name).run(sql, shown=False).splitlines()[2].strip()

    def run(self, name, do, sql, **extra):
        ev = {"s": name, "do": do, "sql": sql, **extra}
        if "read" in do:
            before = self.raw()
            ev["flushed"] = lsn(self.hidden("X", "SELECT pg_current_wal_flush_lsn();"))
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        if do == "write":
            m = re.search(r"^\s*(\d+)\s*$", text, re.M)
            ev["xid"] = int(m.group(1)) if m else None
        if do == "snapshot":
            ev["snapshot"] = cells(text)[0]
        if do == "write+read":
            ev["xid"] = int(self.hidden(name, "SELECT pg_current_xact_id();"))
        if "read" in do:
            snap, vis = cells(text)
            ev["snapshot"] = snap
            ev["visible"] = [int(x) for x in vis.strip("{}").split(",") if x]
            ev["before"], ev["after"] = before, self.raw()
        self.events.append(ev)
        return text

    def look(self, sql):
        return self.session("X").run(sql)

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.look("CREATE EXTENSION pageinspect;\nCREATE EXTENSION pg_buffercache;\n"
           "CREATE EXTENSION pg_walinspect;")
    r.log.clear()
    r.run("C", "none", "CREATE TABLE items (id int) WITH (autovacuum_enabled = off);")
    r.save("01-setup.txt")

    r.run("C", "write", "INSERT INTO items VALUES (1) RETURNING xmin;")
    r.run("R", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;")
    r.run("R", "snapshot", "SELECT pg_current_snapshot();")
    r.run("T", "write", "INSERT INTO items VALUES (2) RETURNING xmin;")
    r.run("U", "begin", "BEGIN;")
    r.run("U", "write", "INSERT INTO items VALUES (3) RETURNING xmin;")
    r.run("U", "rollback", "ROLLBACK;")
    r.run("A", "begin", "BEGIN;")
    r.run("A", "write", "INSERT INTO items VALUES (4) RETURNING xmin;")
    r.look(ITEMS)
    r.save("02-rows.txt")

    r.run("R", "read", READ)
    r.look(ITEMS)
    r.run("C", "read", READ)
    r.look(ITEMS)
    r.run("R", "read", READ)
    r.run("R", "commit", "COMMIT;")
    r.save("03-readers.txt")

    r.run("A", "write+read", "WITH ins AS (INSERT INTO items VALUES (5))\n" + READ)
    r.run("A", "read", READ)
    r.look(ITEMS)
    r.run("A", "commit", "COMMIT;")
    r.save("04-own-rows.txt")

    r.run("G", "begin", "BEGIN;")
    r.run("G", "write+read", "WITH del AS (DELETE FROM items WHERE id = 4)\n" + READ)
    r.run("G", "read", READ)
    r.run("G", "rollback", "ROLLBACK;")
    r.run("D", "write", "DELETE FROM items WHERE id = 1 RETURNING pg_current_xact_id();")
    r.run("E", "begin", "BEGIN;")
    r.run("E", "write", "DELETE FROM items WHERE id = 2 RETURNING pg_current_xact_id();")
    r.run("C", "read", READ)
    r.look(ITEMS)
    r.save("05-deleters.txt")

    r.run("E", "commit", "COMMIT;")
    r.run("H", "none", "SET synchronous_commit = off;")
    r.run("H", "write", "INSERT INTO items VALUES (6) RETURNING xmin;")
    flush_text = r.look("SELECT pg_current_wal_flush_lsn() AS flushed,\n"
                        "       pg_current_wal_insert_lsn() AS inserted;")
    flushed = lsn(cells(flush_text)[0])
    r.run("C", "read", READ)
    r.look(ITEMS)
    r.look("CHECKPOINT;")
    ck = r.look("SELECT redo_lsn FROM pg_control_checkpoint();")
    page_q = ("SELECT b.isdirty, p.lsn\nFROM pg_buffercache AS b,"
              " page_header(get_raw_page('items', 0)) AS p\n"
              "WHERE b.relfilenode = pg_relation_filenode('items')"
              " AND b.relblocknumber = 0;")
    r.look(page_q)
    start = r.hidden("X", "SELECT pg_current_wal_insert_lsn();")
    r.run("C", "read", READ)
    r.look(ITEMS)
    r.look(page_q)
    r.session("X").run("SELECT pg_logical_emit_message(false, 'pgi', 'flush', true);",
                       shown=False)
    wal = r.look("SELECT start_lsn, end_lsn, prev_lsn, record_type, record_length,"
                 " block_fpi_length AS fpi\n"
                 f"FROM pg_get_wal_block_info('{start}', pg_current_wal_flush_lsn(), false)\n"
                 "WHERE relfilenode = pg_relation_filenode('items');")
    h_xid = next(ev["xid"] for ev in r.events if ev["s"] == "H" and ev["do"] == "write")
    commit = r.look("SELECT start_lsn, end_lsn, record_type\n"
                    f"FROM pg_get_wal_records_info('{cells(flush_text)[0]}',"
                    " pg_current_wal_flush_lsn())\n"
                    f"WHERE xid = '{h_xid}' AND resource_manager = 'Transaction';")
    r.save("06-async-and-checkpoint.txt")

    xids = sorted({ev["xid"] for ev in r.events if ev.get("xid")})
    status = r.look("SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                    f"FROM (VALUES {', '.join(f'({x})' for x in xids)}) AS v(x);")
    r.save("08-status.txt")

    fpi = r.session("X").run(
        "SELECT encode(block_fpi_data, 'hex')\n"
        f"FROM pg_get_wal_block_info('{start}', pg_current_wal_flush_lsn())\n"
        "WHERE relfilenode = pg_relation_filenode('items');", shown=False)
    fpi = fpi.splitlines()[2].strip()
    w = cells(wal)
    sysid = value("SELECT system_identifier FROM pg_control_system();")
    seg = value("SELECT setting FROM pg_settings WHERE name = 'wal_segment_size';")
    loc = value("SELECT reltablespace || ' ' || (SELECT oid FROM pg_database WHERE datname ="
                " current_database()) || ' ' || pg_relation_filenode('items')"
                " FROM pg_class WHERE relname = 'items';").split()
    for s in r.sessions.values():
        s.close()
    server = value("SELECT version();")
    fixture = {
        "server": server, "events": r.events,
        "status": {int(x): v for x, v in re.findall(r"^\s*(\d+)\s*\|\s*(\w[\w ]*?)\s*$",
                                                   status, re.M)},
        "async_commit": {"xid": h_xid, "end": lsn(cells(commit)[1])},
        "redo": lsn(cells(ck)[0]),
        "fpi": {"start": lsn(w[0]), "end": lsn(w[1]), "prev": lsn(w[2]), "type": w[3],
                "length": int(w[4]), "image": fpi},
        "sysid": int(sysid), "seg_size": int(seg),
        "locator": [int(loc[0]) or 1663, int(loc[1]), int(loc[2])],
    }
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    first = next(ev for ev in r.events if ev["s"] == "C" and ev["do"] == "read"
                 and ev["flushed"] >= flushed)
    if first["flushed"] >= fixture["async_commit"]["end"]:
        return "the asynchronous commit was flushed before C's read: run again"
    run = subprocess.run([sys.executable, "-m", "tinypg", "visibility",
                          "tests/fixtures/pg19_visibility.json"], cwd=REPO,
                         capture_output=True, text=True)
    out.save("07-tinypg-visibility.txt",
             f"$ python3 -m tinypg visibility tests/fixtures/pg19_visibility.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 07"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54332)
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
