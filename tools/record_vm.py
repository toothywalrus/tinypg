"""Record lesson 15's evidence ("The visibility map") from a PostgreSQL 19
cluster of its own.

    python3 tools/record_vm.py --out DIR --workdir SCRATCH/rec15 --port 54352

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, never touches any other server, and stops the cluster at the end.

Sessions take turns as in lessons 11 to 14: W writes, R reads, V runs
VACUUM, X only looks (pageinspect, pg_visibility, pg_walinspect). After
every step X saves, without showing it, the map's page 0 and the WAL
records the step wrote on the table and its map, for the fixture.

A table t (id int PRIMARY KEY, note text) of 700 rows with an 1100-byte
note, 7 rows to a page, 100 pages:
  01 the inserts; no map yet; block 0's header.
  02 R's index-only scan, twice, and the map afterwards; the WAL records
     the first scan wrote.
  03 the map's page: its header and its first bytes.
  04 W deletes one row in block 50 and one in block 51; the map's bits and
     byte for them, and the DELETE records.
  05 VACUUM (VERBOSE): which pages it scanned; the map.
  06 W deletes one row in block 10 and one in block 11; VACUUM again.
  07 VACUUM (FREEZE, VERBOSE), twice; the map's bytes after the first.
  08 tinypg's replay (python3 -m tinypg vm on the fixture).

VACUUM (VERBOSE)'s lines about read and write rates, buffer usage and
system usage are left out of the outputs: they vary from run to run.

Writes:
  DIR/NN-*.txt                  the sessions' statements and psql's
                                output, and tinypg's replay (08)
  tests/fixtures/pg19_vm.json   every step with its WAL records on t and
                                t's map, the map's page 0 after it, and
                                for each VACUUM its report; the rows' TIDs
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402
from record_vacuum import lsn, lsn_text, quiet, unaligned  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_vm.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}
NOTE = "repeat('x', 1100)"
IOS = ("EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF, BUFFERS OFF)\n"
       "SELECT count(*) FROM t WHERE id > 0;")
SUMMARY = "SELECT * FROM pg_visibility_map_summary('t');"
VACUUM = "VACUUM (VERBOSE, PROCESS_TOAST false) t;"
FREEZE = "VACUUM (FREEZE, VERBOSE, PROCESS_TOAST false) t;"
WAL = ("SELECT start_lsn::text, CASE relforknumber WHEN 2 THEN 't_vm' ELSE 't' END,\n"
       "       relblocknumber, record_type, description\n"
       "FROM pg_get_wal_block_info('{a}', '{b}')\n"
       "WHERE relfilenode = pg_relation_filenode('t') AND relforknumber IN (0, 2)\n"
       "ORDER BY start_lsn, block_id;")


class Recording:
    def __init__(self, out):
        self.out = out
        self.log = []
        self.events = []
        self.sessions = {}
        self.mark = None

    def session(self, name):
        if name not in self.sessions:
            self.sessions[name] = Live(name, self.log)
        return self.sessions[name]

    def hidden(self, sql):
        x = self.session("X")
        x.run("\\pset format unaligned\n\\pset tuples_only on", shown=False)
        text = x.run(sql, shown=False)
        x.run("\\pset format aligned\n\\pset tuples_only off", shown=False)
        return unaligned(text)

    def lsn(self):
        return lsn(self.hidden("SELECT pg_current_wal_insert_lsn();")[0][0])

    def step(self, name, do, sql, shown=True, **extra):
        """One statement in session name; then X saves the WAL records it
        wrote on t and its map, and the map's page 0 if there is one."""
        if self.mark is None:
            self.mark = self.lsn()
        ev = {"s": name, "do": do, "sql": sql, **extra}
        text = self.session(name).run(sql, shown=shown and do != "vacuum")
        assert "ERROR" not in text, text
        if do == "write":
            ev["xid"] = int(re.search(r"^\s*(\d+)\s*(\||$)", text, re.M).group(1))
        if do == "vacuum":
            ev["verbose"] = quiet(text)
            self.log.append(f"{name}=> {sql}\n" + quiet(text))
        if do == "ios":
            ev["heap_fetches"] = int(re.search(r"Heap Fetches: (\d+)", text).group(1))
        self.hidden("SELECT pg_logical_emit_message(false, 'pgi', 'flush', true);")
        end = self.lsn()
        ev["lsn"] = [lsn_text(self.mark), lsn_text(end)]
        ev["wal"] = self.hidden(WAL.format(a=lsn_text(self.mark), b=lsn_text(end)))
        self.mark = end
        if int(self.hidden("SELECT pg_relation_size('t', 'vm');")[0][0]):
            ev["vm"] = self.hidden("SELECT encode(get_raw_page('t', 'vm', 0), 'hex');")[0][0]
        self.events.append(ev)
        return text

    def look(self, sql):
        return self.session("X").run(sql)

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def write(r, sql):
    return r.step("W", "write", sql)


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.look("CREATE EXTENSION pageinspect;\nCREATE EXTENSION pg_visibility;\n"
           "CREATE EXTENSION pg_walinspect;")
    r.log.clear()
    r.step("W", "none", "CREATE TABLE t (id int PRIMARY KEY, note text)\n"
           "WITH (autovacuum_enabled = off);")
    write(r, "WITH new AS (\n"
          f"  INSERT INTO t SELECT i, {NOTE} FROM generate_series(1, 700) i\n"
          "  RETURNING pg_current_xact_id() AS xid)\n"
          "SELECT xid, count(*) FROM new GROUP BY xid;")
    r.look("SELECT pg_relation_size('t') / 8192 AS pages,\n"
           "       pg_relation_size('t', 'vm') AS vm_bytes;")
    r.look(SUMMARY)
    r.look("SELECT lower, upper, prune_xid, flags FROM page_header(get_raw_page('t', 0));")
    r.save("01-setup.txt")

    r.session("R").run("SET enable_seqscan = off;\nSET enable_bitmapscan = off;")
    r.step("R", "ios", IOS)
    r.look(SUMMARY)
    r.look("SELECT pg_relation_size('t', 'vm') AS vm_bytes;")
    r.look("SELECT lower, upper, prune_xid, flags FROM page_header(get_raw_page('t', 0));")
    first = r.events[-1]
    r.look("SELECT record_type, CASE relforknumber WHEN 2 THEN 't_vm' ELSE 't' END AS fork,\n"
           "       count(*) AS blocks, min(relblocknumber) AS first, max(relblocknumber) AS last\n"
           f"FROM pg_get_wal_block_info('{first['lsn'][0]}', '{first['lsn'][1]}')\n"
           "WHERE relfilenode = pg_relation_filenode('t') AND relforknumber IN (0, 2)\n"
           "GROUP BY 1, 2 ORDER BY 1, 2;")
    r.look("SELECT relblocknumber AS blk, description\n"
           f"FROM pg_get_wal_block_info('{first['lsn'][0]}', '{first['lsn'][1]}')\n"
           "WHERE relfilenode = pg_relation_filenode('t') AND relforknumber = 0\n"
           "ORDER BY start_lsn LIMIT 1;")
    r.step("R", "ios", IOS)
    r.save("02-index-only.txt")

    r.look("SELECT lower, upper, special FROM page_header(get_raw_page('t', 'vm', 0));")
    r.look("SELECT substr(get_raw_page('t', 'vm', 0), 25, 28) AS first_28_bytes;")
    r.save("03-map-page.txt")

    r.look("SELECT id, ctid FROM t WHERE id IN (351, 358);")
    write(r, "DELETE FROM t WHERE id IN (351, 358) RETURNING pg_current_xact_id(), ctid;")
    r.look("SELECT * FROM pg_visibility_map('t') WHERE blkno BETWEEN 49 AND 52;")
    r.look("SELECT substr(get_raw_page('t', 'vm', 0), 25 + 12, 1) AS byte_12;")
    dele = r.events[-1]
    r.look("SELECT start_lsn, CASE relforknumber WHEN 2 THEN 't_vm' ELSE 't' END AS fork,\n"
           "       relblocknumber AS blk, record_type, description\n"
           f"FROM pg_get_wal_block_info('{dele['lsn'][0]}', '{dele['lsn'][1]}')\n"
           "WHERE relfilenode = pg_relation_filenode('t')\n"
           "ORDER BY start_lsn, block_id;")
    r.save("04-delete.txt")

    r.step("V", "vacuum", VACUUM)
    r.look(SUMMARY)
    r.save("05-vacuum.txt")

    r.look("SELECT id, ctid FROM t WHERE id IN (71, 78);")
    write(r, "DELETE FROM t WHERE id IN (71, 78) RETURNING pg_current_xact_id(), ctid;")
    r.step("V", "vacuum", VACUUM)
    r.save("06-threshold.txt")

    r.step("V", "vacuum", FREEZE, aggressive=True)
    r.look(SUMMARY)
    r.look("SELECT substr(get_raw_page('t', 'vm', 0), 25, 28) AS first_28_bytes;")
    r.step("V", "vacuum", FREEZE, aggressive=True)
    r.save("07-freeze.txt")

    tids = r.hidden("SELECT id, ctid FROM t ORDER BY id;")
    for s in r.sessions.values():
        s.close()
    fixture = {
        "server": value("SELECT version();"), "events": r.events,
        "rel_pages": int(value("SELECT pg_relation_size('t') / 8192;")),
        "tids": {int(i): [int(x) for x in t.strip("()").split(",")] for i, t in tids},
    }
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "vm", "tests/fixtures/pg19_vm.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("08-tinypg-vm.txt",
             f"$ python3 -m tinypg vm tests/fixtures/pg19_vm.json\n{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 08"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54352)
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
