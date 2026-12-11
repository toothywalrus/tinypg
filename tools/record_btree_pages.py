"""Record lesson 17's evidence ("B-tree pages and the Lehman-Yao tree")
from a PostgreSQL 19 cluster of its own.

    python3 tools/record_btree_pages.py --out DIR --workdir SCRATCH/rec17 --port 54354

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, never touches any other server, and stops the cluster at the end.

Two sessions take turns as in earlier lessons: W writes, X only looks
(pageinspect, amcheck). X defines one helper over pageinspect first,
without showing it: items(rel, blkno) lists an index page's items as
bt_page_items() does, with the int4 key read out of the data bytes.

  01 table t gets the even numbers 2 to 2000, then CREATE INDEX t_id;
     the metapage and every page's special space as pageinspect reads it.
  02 the bytes: the metapage's contents and each page's special space.
  03 the items of the root and of the leaves, around their ends.
  04 50 odd keys from 801 inserted in one statement; the pages after,
     the items around the split, and amcheck's bt_index_parent_check().
  05 tinypg's replay (python3 -m tinypg btree on the fixture).

Writes:
  DIR/NN-*.txt                          the sessions' statements and
                                        psql's output, and tinypg's (05)
  tests/fixtures/pg19_btree_pages.json  t's rows and their TIDs, the index's
                                        pages after CREATE INDEX and after
                                        the insert, and the new rows' TIDs
"""

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_btree_pages.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}
# items(rel, blkno): bt_page_items() with the data bytes of an int4 key read
# back as a number (little-endian), NULL where the key was truncated away.
HELPERS = """CREATE FUNCTION items(rel text, blk int) RETURNS TABLE
  (itemoffset smallint, ctid tid, itemlen smallint, key int, htid tid) AS $$
  SELECT itemoffset, ctid, itemlen,
         CASE WHEN data = '' THEN NULL ELSE ('x' || split_part(data, ' ', 4)
           || split_part(data, ' ', 3) || split_part(data, ' ', 2)
           || split_part(data, ' ', 1))::bit(32)::int END,
         htid
  FROM bt_page_items(rel, blk)
$$ LANGUAGE sql;"""


class Recording:
    def __init__(self, out):
        self.out = out
        self.log = []
        self.sessions = {}

    def session(self, name):
        if name not in self.sessions:
            self.sessions[name] = Live(name, self.log)
        return self.sessions[name]

    def run(self, name, sql):
        text = self.session(name).run(sql)
        assert "ERROR" not in text, text
        return text

    def look(self, sql):
        return self.run("X", sql)

    def hidden(self, sql):
        x = self.session("X")
        x.run("\\pset format unaligned\n\\pset tuples_only on", shown=False)
        text = x.run(sql, shown=False)
        x.run("\\pset format aligned\n\\pset tuples_only off", shown=False)
        assert "ERROR" not in text, text
        return [l.split("|") for l in text.splitlines() if l]

    def pages(self, rel):
        n = int(self.hidden(f"SELECT pg_relation_size('{rel}') / 8192;")[0][0])
        return {str(b): self.hidden(f"SELECT encode(get_raw_page('{rel}', {b}), 'hex');")[0][0]
                for b in range(n)}

    def rows(self, where=""):
        return [[int(i), *map(int, c.strip("()").split(","))]
                for i, c in self.hidden(f"SELECT id, ctid FROM t {where} ORDER BY id;")]

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()

    def close(self):
        for s in self.sessions.values():
            s.close()


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out)
    r.hidden("CREATE EXTENSION pageinspect;")
    r.hidden("CREATE EXTENSION amcheck;")
    r.hidden(HELPERS)
    r.log.clear()

    r.run("W", "CREATE TABLE t (id int4 NOT NULL) WITH (autovacuum_enabled = off);")
    r.run("W", "INSERT INTO t SELECT 2 * i FROM generate_series(1, 1000) AS i;")
    r.run("W", "CREATE INDEX t_id ON t (id);")
    r.look("SELECT * FROM bt_metap('t_id');")
    r.look("SELECT blkno, type, live_items, free_size, btpo_prev, btpo_next,\n"
           "       btpo_level, btpo_flags\n"
           "FROM bt_multi_page_stats('t_id', 1, -1);")
    r.save("01-build.txt")

    r.look("SELECT lower, upper, special FROM page_header(get_raw_page('t_id', 0));")
    r.look("SELECT substr(get_raw_page('t_id', 0), 25, 48) AS metadata;")
    r.look("SELECT b AS blkno, substr(get_raw_page('t_id', b), 8177, 16) AS special\n"
           "FROM generate_series(0, 4) AS b;")
    r.save("02-bytes.txt")

    r.look("SELECT itemoffset, ctid, itemlen, data FROM bt_page_items('t_id', 3);")
    r.look("SELECT * FROM items('t_id', 1) WHERE itemoffset <= 3 OR itemoffset >= 366;")
    r.look("SELECT * FROM items('t_id', 4) WHERE itemoffset <= 2 OR itemoffset >= 267;")
    r.save("03-items.txt")

    heap = r.rows()
    build = r.pages("t_id")

    r.run("W", "INSERT INTO t SELECT 2 * i + 1 FROM generate_series(400, 449) AS i;")
    r.look("SELECT blkno, type, live_items, free_size, btpo_prev, btpo_next,\n"
           "       btpo_level, btpo_flags\n"
           "FROM bt_multi_page_stats('t_id', 1, -1);")
    r.look("SELECT * FROM items('t_id', 3);")
    r.look("SELECT * FROM items('t_id', 2) WHERE itemoffset <= 2 OR itemoffset >= 212;")
    r.look("SELECT * FROM items('t_id', 5) WHERE itemoffset <= 2 OR itemoffset >= 204;")
    r.look("SELECT bt_index_parent_check('t_id', heapallindexed => true);")
    r.save("04-split.txt")

    inserted = r.rows("WHERE id % 2 = 1")
    after = r.pages("t_id")
    r.close()
    fixture = {"server": value("SELECT version();"), "heap": heap, "build": build,
               "inserted": inserted, "after": after}
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "btree",
                          "tests/fixtures/pg19_btree_pages.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("05-tinypg-btree.txt",
             f"$ python3 -m tinypg btree tests/fixtures/pg19_btree_pages.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 05"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54354)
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
