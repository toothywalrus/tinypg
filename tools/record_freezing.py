"""Record lesson 16's evidence ("Freezing and transaction ID wraparound")
from a PostgreSQL 19 cluster of its own.

    python3 tools/record_freezing.py --out DIR --workdir SCRATCH/rec16 --port 54353

Needs initdb, pg_ctl, pg_resetwal and psql of PostgreSQL 19 on PATH (or
--bindir). It deletes WORKDIR, runs initdb there (data checksums, C
locale, UTF8), starts the cluster on PORT with its socket in WORKDIR only
and autovacuum off, never touches any other server, and stops the
cluster at the end.

Sessions take turns as in lessons 11 to 15: W writes, V runs VACUUM, L1
and L2 lock a row, X only looks (pageinspect, pg_walinspect). X defines
one helper over pageinspect first, without showing it: items(rel) lists
a heap page's tuples with their xmin, xmax and infomask flags.

  01 tables a and b get three rows each, a before a CHECKPOINT and b
     after it; their pages' LSNs against the checkpoint's redo LSN.
  02 VACUUM (VERBOSE) of a, then of b: a's page is frozen, b's is not;
     the tuples, the WAL records, relfrozenxid.
  03 the freezing settings; VACUUM (FREEZE, VERBOSE) of b.
  04 multixacts: L1 and L2 both lock m's row FOR SHARE; its xmax, the
     multixact's members; VACUUM (FREEZE, VERBOSE) of m.
  05 the jump: w gets a row, a database-wide VACUUM (FREEZE) freezes it,
     w gets a second row; then the server is stopped, pg_resetwal sets the
     next xid to 2^31 + 2^20 and the oldest xid to 2^31, and it is
     started again. The rows before and after.
  06 tinypg's replay (python3 -m tinypg freeze on the fixture).

No transaction runs between the two halves of 05: pg_resetwal rewrites
pg_control, which is how the next xid moves by two billion. The cluster
is thrown away afterwards; pg_resetwal is not for a cluster with data
anyone wants.

VACUUM (VERBOSE)'s lines about read and write rates, buffer usage and
system usage are left out of the outputs: they vary from run to run.
pg_ctl stop prints a dot per second it waits; the dots are written as
three.

Writes:
  DIR/NN-*.txt                       the sessions' statements and psql's
                                     output, and tinypg's replay (06)
  tests/fixtures/pg19_freezing.json  each VACUUM with its table's page
                                     before and after, the cutoffs'
                                     inputs and its report; the
                                     multixact; the rows around the jump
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

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_freezing.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}
NEXT_XID = 2**31 + 2**20        # a multiple of 2^20: pg_xact's segment starts there
OLDEST_XID = 2**31
HELPERS = """CREATE FUNCTION items(rel text) RETURNS TABLE
  (lp int, xmin xid, xmax xid, infomask text, flags text) AS $$
  SELECT lp, t_xmin, t_xmax, to_hex(t_infomask),
         (SELECT string_agg(replace(f, 'HEAP_', ''), ' ')
          FROM unnest(raw_flags || combined_flags) f
          WHERE f NOT IN ('HEAP_HASVARWIDTH', 'HEAP_HASNULL'))
  FROM heap_page_items(get_raw_page(rel, 0)),
       heap_tuple_infomask_flags(t_infomask, t_infomask2)
  WHERE lp_flags = 1 ORDER BY lp
$$ LANGUAGE sql;"""
WAL = ("SELECT start_lsn, CASE relfilenode WHEN pg_relation_filenode('{t}') THEN '{t}'"
       " ELSE '?' END\n"
       "       || CASE relforknumber WHEN 1 THEN '_fsm' WHEN 2 THEN '_vm' ELSE '' END AS rel,\n"
       "       relblocknumber AS blk, record_type, block_fpi_length AS fpi, description\n"
       "FROM pg_get_wal_block_info('{a}', '{b}')\n"
       "WHERE relfilenode = pg_relation_filenode('{t}')\n"
       "ORDER BY start_lsn, block_id;")

SHOWN_WAL = ("SELECT CASE relforknumber WHEN 1 THEN '{t}_fsm' WHEN 2 THEN '{t}_vm' ELSE '{t}' END"
             " AS rel,\n"
             "       record_type, block_fpi_length AS fpi,\n"
             "       substring(description from 'vm_flags: (0x[0-9a-f]+)') AS vm_flags,\n"
             "       substring(description from ', plans: (.*)$') AS freeze_plans\n"
             "FROM pg_get_wal_block_info('{a}', '{b}')\n"
             "WHERE relfilenode = pg_relation_filenode('{t}')\n"
             "ORDER BY start_lsn, block_id;")

class Recording:
    def __init__(self, out):
        self.out = out
        self.log = []
        self.sessions = {}
        self.vacuums = []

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

    def one(self, sql):
        return self.hidden(sql)[0][0]

    def lsn(self):
        return lsn(self.one("SELECT pg_current_wal_insert_lsn();"))

    def run(self, name, sql):
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        return text

    def look(self, sql):
        return self.session("X").run(sql)

    def vacuum(self, table, sql, aggressive=False, **extra):
        """VACUUM in session V, with its table's page and the inputs to its
        cutoffs saved before, and the page, the WAL records on the table
        and the report saved after."""
        rel = self.hidden(f"SELECT relfrozenxid, relminmxid FROM pg_class WHERE relname = '{table}';")
        ev = {"table": table, "sql": sql, "aggressive": aggressive,
              "before": self.one(f"SELECT encode(get_raw_page('{table}', 0), 'hex');"),
              "relfrozenxid": int(rel[0][0]), "relminmxid": int(rel[0][1]),
              "next_xid": int(self.one("SELECT pg_snapshot_xmax(pg_current_snapshot());")),
              "redo_lsn": self.one("SELECT redo_lsn FROM pg_control_checkpoint();"), **extra}
        start = self.lsn()
        text = self.session("V").run(sql, shown=False)
        assert "ERROR" not in text, text
        ev["verbose"] = quiet(text)
        self.log.append(f"V=> {sql}\n" + quiet(text))
        self.hidden("SELECT pg_logical_emit_message(false, 'pgi', 'flush', true);")
        end = self.lsn()
        ev["lsn"] = [lsn_text(start), lsn_text(end)]
        ev["wal"] = self.hidden(WAL.format(t=table, a=lsn_text(start), b=lsn_text(end)))
        ev["after"] = self.one(f"SELECT encode(get_raw_page('{table}', 0), 'hex');")
        ev["vm"] = self.hidden(f"SELECT all_visible, all_frozen FROM pg_visibility_map('{table}', 0);")
        self.vacuums.append(ev)
        return ev

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def xid_of(text):
    return int(re.search(r"^\s*(\d+)\s*$", text, re.M).group(1))


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.look("CREATE EXTENSION pageinspect;\nCREATE EXTENSION pg_walinspect;\n"
           "CREATE EXTENSION pg_visibility;")
    r.hidden(HELPERS)
    r.log.clear()
    statuses = {}

    def write(name, sql):
        text = r.run(name, sql)
        statuses[xid_of(text)] = "committed"
        return text

    r.run("W", "CREATE TABLE a (id int, note text) WITH (autovacuum_enabled = off);\n"
          "CREATE TABLE b (id int, note text) WITH (autovacuum_enabled = off);")
    write("W", "BEGIN;\nINSERT INTO a VALUES (1, 'one'), (2, 'two'), (3, 'three');\n"
          "SELECT pg_current_xact_id();\nCOMMIT;")
    r.run("X", "CHECKPOINT;")
    write("W", "BEGIN;\nINSERT INTO b VALUES (1, 'one'), (2, 'two'), (3, 'three');\n"
          "SELECT pg_current_xact_id();\nCOMMIT;")
    r.look("SELECT redo_lsn FROM pg_control_checkpoint();")
    r.look("SELECT 'a' AS rel, lsn FROM page_header(get_raw_page('a', 0))\n"
           "UNION ALL SELECT 'b', lsn FROM page_header(get_raw_page('b', 0));")
    r.look("SELECT * FROM items('a');")
    r.save("01-setup.txt")

    va = r.vacuum("a", "VACUUM (VERBOSE, PROCESS_TOAST false) a;")
    vb = r.vacuum("b", "VACUUM (VERBOSE, PROCESS_TOAST false) b;")
    r.look("SELECT * FROM items('a');")
    r.look("SELECT * FROM items('b');")
    r.look(SHOWN_WAL.format(t="a", a=va["lsn"][0], b=va["lsn"][1]))
    r.look("SELECT relname, relfrozenxid, age(relfrozenxid) FROM pg_class\n"
           "WHERE relname IN ('a', 'b') ORDER BY relname;")
    r.save("02-vacuum.txt")

    r.look("SELECT name, setting FROM pg_settings\n"
           "WHERE name IN ('vacuum_freeze_min_age', 'vacuum_freeze_table_age',\n"
           "               'autovacuum_freeze_max_age') ORDER BY name;")
    vf = r.vacuum("b", "VACUUM (FREEZE, VERBOSE, PROCESS_TOAST false) b;", aggressive=True)
    r.look("SELECT * FROM items('b');")
    r.look(SHOWN_WAL.format(t="b", a=vf["lsn"][0], b=vf["lsn"][1]))
    r.save("03-freeze.txt")

    r.run("W", "CREATE TABLE m (id int PRIMARY KEY, note text)"
          " WITH (autovacuum_enabled = off);")
    write("W", "BEGIN;\nINSERT INTO m VALUES (1, 'one');\nSELECT pg_current_xact_id();\nCOMMIT;")
    lockers = []
    for name in ("L1", "L2"):
        text = r.run(name, "BEGIN;\nSELECT id FROM m WHERE id = 1 FOR SHARE;\n"
                     "SELECT pg_current_xact_id();")
        lockers.append(xid_of(text.split("pg_current_xact_id")[-1]))
    r.look("SELECT * FROM items('m');")
    multi = int(r.one("SELECT t_xmax FROM heap_page_items(get_raw_page('m', 0)) WHERE lp = 1;"))
    r.look("SELECT * FROM pg_get_multixact_members((SELECT t_xmax FROM\n"
           "  heap_page_items(get_raw_page('m', 0)) WHERE lp = 1));")
    members = r.hidden(f"SELECT xid, mode FROM pg_get_multixact_members('{multi}');")
    for name, xid in zip(("L1", "L2"), lockers):
        r.run(name, "COMMIT;")
        statuses[xid] = "committed"
    r.look("SELECT relminmxid FROM pg_class WHERE relname = 'm';")
    vm = r.vacuum("m", "VACUUM (FREEZE, VERBOSE, PROCESS_TOAST false) m;", aggressive=True,
                  multis={str(multi): {"members": [[int(x), m] for x, m in members],
                                       "lock_only": True}})
    r.look("SELECT * FROM items('m');")
    r.look("SELECT relminmxid FROM pg_class WHERE relname = 'm';")
    r.save("04-multixact.txt")

    r.run("W", "CREATE TABLE w (id int, note text) WITH (autovacuum_enabled = off);")
    write("W", "BEGIN;\nINSERT INTO w VALUES (1, 'frozen');\nSELECT pg_current_xact_id();\n"
          "COMMIT;")
    text = r.session("V").run("VACUUM (FREEZE);")
    assert "ERROR" not in text, text
    write("W", "BEGIN;\nINSERT INTO w VALUES (2, 'not frozen');\nSELECT pg_current_xact_id();\n"
          "COMMIT;")
    r.look("SELECT xmin, * FROM w;")
    r.look("SELECT * FROM items('w');")
    r.look("SELECT datname, datfrozenxid FROM pg_database ORDER BY oid;")
    r.look("CHECKPOINT;")
    r.look("SELECT next_xid, oldest_xid, oldest_xid_dbid FROM pg_control_checkpoint();")
    before = {"rows": r.hidden("SELECT lp, t_xmin, t_infomask FROM"
                               " heap_page_items(get_raw_page('w', 0)) ORDER BY lp;"),
              "control": r.hidden("SELECT next_xid, oldest_xid FROM pg_control_checkpoint();")}
    for s in r.sessions.values():
        s.close()
    r.sessions.clear()
    r.log.append(re.sub(r"shut down\.+ done", "shut down... done", c.stop()))
    run = subprocess.run([c.tool("pg_resetwal"), "-D", c.data, "-x", str(NEXT_XID),
                          "-u", str(OLDEST_XID)], capture_output=True, text=True, check=True)
    r.log.append(f"$ pg_resetwal -D . -x {NEXT_XID} -u {OLDEST_XID}\n{run.stdout}{run.stderr}")
    c.settings["log_min_messages"] = "debug1"
    offset = c.log_size()
    c.start()
    c.settings.pop("log_min_messages")
    r.log.append("$ pg_ctl -D . start\n")
    wrap = [l for l in c.log_since(offset).splitlines() if "transaction ID wrap limit" in l]
    r.log.append("$ grep 'transaction ID wrap limit' server.log\n" + "".join(l + "\n" for l in wrap))
    r.look("SELECT next_xid, oldest_xid, oldest_xid_dbid FROM pg_control_checkpoint();")
    r.look("SELECT xmin, * FROM w;")
    r.look("SELECT * FROM items('w');")
    r.look("SELECT relname, relfrozenxid, age(relfrozenxid) FROM pg_class WHERE relname = 'w';")
    after = {"rows": r.hidden("SELECT lp, t_xmin, t_infomask FROM"
                              " heap_page_items(get_raw_page('w', 0)) ORDER BY lp;"),
             "visible": r.hidden("SELECT id FROM w ORDER BY id;"),
             "relfrozenxid": r.hidden("SELECT relfrozenxid, age(relfrozenxid) FROM pg_class"
                                      " WHERE relname = 'w';"),
             "control": r.hidden("SELECT next_xid, oldest_xid FROM pg_control_checkpoint();"),
             "wrap_log": wrap}
    r.save("05-wraparound.txt")
    for s in r.sessions.values():
        s.close()

    fixture = {
        "server": value("SELECT version();"), "statuses": {str(k): v for k, v in statuses.items()},
        "vacuums": r.vacuums,
        "jump": {"next_xid": NEXT_XID, "oldest_xid": OLDEST_XID, "before": before,
                 "after": after},
    }
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "freeze",
                          "tests/fixtures/pg19_freezing.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("06-tinypg-freeze.txt",
             f"$ python3 -m tinypg freeze tests/fixtures/pg19_freezing.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 06"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54353)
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
