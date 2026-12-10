"""Record lesson 11's evidence ("Snapshots: what a transaction can see")
from a PostgreSQL 19 cluster of its own.

    python3 tools/record_snapshots.py --out DIR --workdir SCRATCH/rec11 --port 54331

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off (an autovacuum worker would take xids of its own), so that the xids
are the same on every run. It never touches any other server, and stops
the cluster at the end.

Several psql sessions stay open and take turns; each is named by a letter,
which is also its application_name. A table items (id int), one row, then:
  02 sessions A and B each insert a row and stay open; C, a third session,
     takes snapshots (each of C's statements is a transaction of its own);
  03 B commits; C and A take snapshots;
  04 Q (READ COMMITTED) and R (REPEATABLE READ) begin and read;
  05 A commits; Q and R read again; C asks pg_stat_activity for their
     backend_xmin; Q and R commit;
  06 S begins REPEATABLE READ and sends nothing; T inserts a row and
     commits, U inserts one and rolls back; S reads; T inserts again; S
     reads again;
  07 P inserts at the top level, then under a savepoint, then in 70
     subtransactions of a DO block; T inserts a row and commits; C reads
     P's subtransaction cache from pg_stat_get_backend_subxact() and takes
     snapshots before and after P commits.
Every statement that reads items also returns pg_current_snapshot(), the
snapshot it ran with. tinypg replays the same sessions (08).

Writes:
  DIR/NN-*.txt                        the sessions' statements and psql's
                                      output, and tinypg's replay (08)
  tests/fixtures/pg19_snapshots.json  every statement, in order, with the
                                      session that sent it and what it
                                      returned
"""

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_snapshots.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}

READ = "SELECT pg_current_snapshot(), array_agg(id ORDER BY id) AS visible FROM items;"
COUNT = ("SELECT pg_current_snapshot(), count(*) AS visible,\n"
         "       count(*) FILTER (WHERE id > 100) AS from_the_loop FROM items;")
ACTIVITY = ("SELECT application_name AS session, backend_xid, backend_xmin, state\n"
            "FROM pg_stat_activity WHERE application_name IN ('Q', 'R') ORDER BY 1;")
SUBXACT = ("SELECT a.application_name AS session, s.subxact_count, s.subxact_overflowed\n"
           "FROM pg_stat_get_backend_idset() AS b(id)\n"
           "JOIN pg_stat_activity AS a ON a.pid = pg_stat_get_backend_pid(b.id),\n"
           "     pg_stat_get_backend_subxact(b.id) AS s\n"
           "WHERE a.application_name = 'P';")
LOOP = ("DO $$\nBEGIN\n  FOR i IN 1..70 LOOP\n    BEGIN  -- a block with an EXCEPTION clause"
        " runs as a subtransaction\n      INSERT INTO items VALUES (100 + i);\n"
        "    EXCEPTION WHEN unique_violation THEN NULL;\n    END;\n  END LOOP;\nEND $$;")


def cells(text):
    """The first data row of psql's aligned output, as a list of strings."""
    lines = text.splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("-") and set(l) <= set("-+"))
    return [c.strip() for c in lines[i + 1].split("|")]


def rows(text):
    lines = text.splitlines()
    i = next(i for i, l in enumerate(lines) if l.startswith("-") and set(l) <= set("-+"))
    out = []
    for l in lines[i + 1:]:
        if l.startswith("("):
            break
        out.append([c.strip() for c in l.split("|")])
    return out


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

    def run(self, name, do, sql, **extra):
        """Send sql in session name; do says what tinypg's replay does with
        it. Returns psql's output."""
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        ev = {"s": name, "do": do, "sql": sql, **extra}
        if do == "write":
            ev["xid"] = int(cells(text)[0])
        elif do == "read":
            snap, vis = cells(text)
            ev["snapshot"] = snap
            ev["visible"] = [int(x) for x in vis.strip("{}").split(",") if x]
        elif do == "count":
            snap, n, loop = cells(text)
            ev["snapshot"], ev["visible"], ev["from_the_loop"] = snap, int(n), int(loop)
        elif do == "subxact":
            ev["count"], ev["overflowed"] = int(cells(text)[1]), cells(text)[2] == "t"
        elif do == "activity":
            ev["rows"] = rows(text)
        elif do == "loop-xids":
            lo, hi, n = cells(text)
            ev["first"], ev["last"], ev["n"] = int(lo), int(hi), int(n)
        self.events.append(ev)
        return text

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.run("C", "none", "CREATE TABLE items (id int)\n"
          "    WITH (autovacuum_enabled = off);")
    r.run("C", "write", "INSERT INTO items VALUES (1) RETURNING xmin;")
    r.run("C", "read", READ)
    r.save("01-setup.txt")

    r.run("A", "begin", "BEGIN;")
    r.run("A", "write", "INSERT INTO items VALUES (2) RETURNING xmin;")
    r.run("B", "begin", "BEGIN;")
    r.run("B", "write", "INSERT INTO items VALUES (3) RETURNING xmin;")
    r.run("C", "read", READ)
    r.save("02-two-writers.txt")

    r.run("B", "commit", "COMMIT;")
    r.run("C", "read", READ)
    r.run("A", "read", READ)
    r.save("03-commit-b.txt")

    r.run("Q", "begin", "BEGIN;")
    r.run("Q", "read", READ)
    r.run("R", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;")
    r.run("R", "read", READ)
    r.save("04-two-levels.txt")

    r.run("A", "commit", "COMMIT;")
    r.run("Q", "read", READ)
    r.run("R", "read", READ)
    r.run("C", "activity", ACTIVITY)
    r.run("Q", "commit", "COMMIT;")
    r.run("R", "commit", "COMMIT;")
    r.save("05-commit-a.txt")

    r.run("S", "begin rr", "BEGIN ISOLATION LEVEL REPEATABLE READ;")
    r.run("T", "write", "INSERT INTO items VALUES (4) RETURNING xmin;")
    r.run("U", "begin", "BEGIN;")
    r.run("U", "write", "INSERT INTO items VALUES (5) RETURNING xmin;")
    r.run("U", "rollback", "ROLLBACK;")
    r.run("S", "read", READ)
    r.run("T", "write", "INSERT INTO items VALUES (6) RETURNING xmin;")
    r.run("S", "read", READ)
    r.run("S", "commit", "COMMIT;")
    r.save("06-first-statement.txt")

    r.run("P", "begin", "BEGIN;")
    r.run("P", "write", "INSERT INTO items VALUES (7) RETURNING xmin;")
    r.run("P", "savepoint", "SAVEPOINT s1;")
    r.run("P", "write", "INSERT INTO items VALUES (8) RETURNING xmin;")
    r.run("C", "subxact", SUBXACT)
    r.run("P", "loop", LOOP, n=70)
    r.run("T", "write", "INSERT INTO items VALUES (9) RETURNING xmin;")
    r.run("C", "subxact", SUBXACT)
    r.run("C", "count", COUNT)
    r.run("P", "commit", "COMMIT;")
    r.run("C", "count", COUNT)
    r.run("C", "loop-xids", "SELECT min(xmin::text::int) AS first, max(xmin::text::int) AS last,\n"
          "       count(DISTINCT xmin::text) AS xids FROM items WHERE id > 100;")
    r.save("07-subxacts.txt")

    for s in r.sessions.values():
        s.close()
    server = value("SELECT version();")
    with open(FIXTURE, "w") as f:
        json.dump({"server": server, "events": r.events}, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "snapshots",
                          "tests/fixtures/pg19_snapshots.json"], cwd=REPO,
                         capture_output=True, text=True)
    out.save("08-tinypg-snapshots.txt",
             f"$ python3 -m tinypg snapshots tests/fixtures/pg19_snapshots.json\n{run.stdout}"
             f"{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 08"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54331)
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
