"""Record lesson 10's evidence ("xmin, xmax and the life of a row version")
from a PostgreSQL 19 cluster of its own.

    python3 tools/record_versions.py --out DIR --workdir SCRATCH/rec10 --port 54324

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, and installs pageinspect. It never touches any other server, and
stops the cluster at the end.

A table accounts (id int PRIMARY KEY, balance int), three rows, then five
steps, each its own transaction:
  1. UPDATE accounts SET balance = balance + 10 WHERE id = 1
  2. the same again
  3. UPDATE accounts SET id = 20 WHERE id = 2
  4. DELETE FROM accounts WHERE id = 3
  5. UPDATE accounts SET balance = 0 WHERE id = 1, rolled back
For each step it records the heap page right after the statement, with
get_raw_page(), and shows its line pointers; then it reads the table with
a SELECT, which sets hint bits (lesson 12) on the versions it looks at,
and records the page again. tinypg applies each step to the page as the
SELECT before it left it, and compares with the page after the step.
At the end: the page's line pointers once more, currtid2() for each
original row, the transactions' statuses, and the primary key's index
entries.

Writes:
  DIR/NN-*.txt                     psql output, verbatim, and tinypg's
                                   comparison (08)
  tests/fixtures/pg19_versions.json  the pages, the steps' xids and the
                                   statuses and currtid2() results
"""

import argparse
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out, psql, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_versions.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}

ITEMS = ("SELECT lp, t_xmin AS xmin, t_xmax AS xmax, t_ctid,\n"
         "       replace(array_to_string(raw_flags, ' '), 'HEAP_', '') AS flags\n"
         "FROM heap_page_items(get_raw_page('accounts', 0)),\n"
         "     heap_tuple_infomask_flags(t_infomask, t_infomask2)\nORDER BY lp;\n")
TABLE = "SELECT ctid, xmin, xmax, * FROM accounts;\n"
STEPS = [
    ("02-hot", "UPDATE accounts SET balance = balance + 10 WHERE id = 1;", True),
    ("03-hot-again", "UPDATE accounts SET balance = balance + 10 WHERE id = 1;", True),
    ("04-key", "UPDATE accounts SET id = 20 WHERE id = 2;", True),
    ("05-delete", "DELETE FROM accounts WHERE id = 3;", True),
    ("06-rollback", "UPDATE accounts SET balance = 0 WHERE id = 1;", False),
]


def raw_page():
    return value("SELECT encode(get_raw_page('accounts', 0), 'hex');")


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    psql("CREATE EXTENSION pageinspect;", echo=False)
    setup = psql("CREATE TABLE accounts (id int PRIMARY KEY, balance int)\n"
                 "    WITH (autovacuum_enabled = off);\n"
                 "INSERT INTO accounts VALUES (1, 100), (2, 200), (3, 300);\n")
    inserted = raw_page()
    insert_xid = int(value("SELECT t_xmin FROM heap_page_items(get_raw_page('accounts', 0))"
                           " WHERE lp = 1;"))
    setup += psql(ITEMS)
    setup += psql(TABLE)
    steps, before = [], raw_page()
    for name, sql, commit in STEPS:
        text = psql(f"BEGIN;\n{sql}\nSELECT pg_current_xact_id() AS xid;\n"
                    + ("COMMIT;\n" if commit else "ROLLBACK;\n"))
        xid = int(re.search(r"^\s*(\d+)\s*$", text, re.M).group(1))
        after = raw_page()
        text += psql(ITEMS + "SELECT prune_xid FROM page_header(get_raw_page('accounts', 0));\n")
        text += psql(TABLE)
        settled = raw_page()
        out.save(f"{name}.txt", text)
        steps.append({"name": name, "sql": sql, "xid": xid, "commit": commit,
                      "before": before, "after": after})
        before = settled
    xids = [insert_xid] + [s["xid"] for s in steps]
    values = ", ".join(f"({x})" for x in xids)
    chains = psql(ITEMS + "SELECT t AS tid, currtid2('accounts', t) AS latest\n"
                  "FROM (VALUES ('(0,1)'::tid), ('(0,2)'), ('(0,3)')) AS v(t);\n"
                  "SELECT x AS xid, pg_xact_status(x::text::xid8)\n"
                  f"FROM (VALUES {values}) AS v(x);\n")
    latest = re.findall(r"^\s*\((\d+),(\d+)\)\s*\|\s*\((\d+),(\d+)\)\s*$", chains, re.M)
    status = dict(re.findall(r"^\s*(\d+)\s*\|\s*(\w[\w ]*?)\s*$", chains, re.M))
    index = psql("SELECT itemoffset, ctid, data\n"
                 "FROM bt_page_items('accounts_pkey', 1);\n")
    server = value("SELECT version();")
    out.save("01-setup.txt", setup)
    out.save("07-chains.txt", chains)
    out.save("09-index.txt", index)
    with open(FIXTURE, "w") as f:
        json.dump({"server": server, "columns": ["int4", "int4"], "inserted": inserted,
                   "insert_xid": insert_xid,
                   "steps": steps, "final": before,
                   "latest": {f"({a},{b})": [int(c_), int(d)] for a, b, c_, d in latest},
                   "status": {int(k): v for k, v in status.items()}}, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "versions",
                          "tests/fixtures/pg19_versions.json"], cwd=REPO,
                         capture_output=True, text=True, check=True)
    out.save("08-tinypg-versions.txt",
             f"$ python3 -m tinypg versions tests/fixtures/pg19_versions.json\n{run.stdout}")
    return None


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54324)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(args.out)
    c = Cluster(args.workdir, args.port, SETTINGS)
    why = attempt(c, out)
    if why:
        sys.exit(why)
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
