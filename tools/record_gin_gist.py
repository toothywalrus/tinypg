"""Record lesson 21's evidence ("GIN and GiST, briefly") from a PostgreSQL
19 cluster of its own.

    python3 tools/record_gin_gist.py --out DIR --workdir SCRATCH/rec21 --port 54358

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there (data checksums, C locale, UTF8),
starts the cluster on PORT with its socket in WORKDIR only and autovacuum
off, never touches any other server, and stops the cluster at the end.

W writes, X only looks (pageinspect).

  01 table n: the numbers 1 to 3000, each with the array of its divisors
     up to 100, and a GIN index on the arrays: its pages.
  02 searches for rows that contain two keys, one key, or one of two.
  03 three more rows: the pending list, and cleaning it.
  04 table p: 1,000 random points inserted one by one into a GiST index;
     the root's items, the pages, some items of a leaf.
  05 searches for the points in a box, and for the nearest three.
  06 one more point: which leaf it went to, and the root after it.
  07 an exclusion constraint on a range, the job only GiST does.
  08 tinypg reading the same pages (python3 -m tinypg gin / gist).

Writes:
  DIR/NN-*.txt                       the sessions' statements and output
  tests/fixtures/pg19_gin_gist.json  the rows with their TIDs, the indexes'
                                     pages, and what the searches returned
"""

import argparse
import json
import os
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out, value  # noqa: E402
from record_btree_inserts import Recording as Base  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_gin_gist.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "log_timezone": "UTC",
            "timezone": "UTC"}
EXPLAIN = "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF)\n"
META = ("SELECT pending_head, n_pending_pages, n_pending_tuples,\n"
        "       n_total_pages, n_entry_pages, n_data_pages, n_entries\n"
        "FROM gin_metapage_info(get_raw_page('n_divs', 0));")
BOXES = ["(40,40),(50,50)", "(35,45),(50,60)"]


class Recording(Base):
    def tids(self, sql):
        """The TIDs a query returns, as [block, offset] pairs."""
        return [list(map(int, r[0].strip("()").split(","))) for r in self.hidden(sql)]


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out, c.data)
    r.hidden("CREATE EXTENSION pageinspect;")
    r.log.clear()
    fixture = {"gin": {}, "gist": {}}

    r.run("W", "CREATE TABLE n (i int4, divs int4[]) WITH (autovacuum_enabled = off);\n"
               "INSERT INTO n\n"
               "SELECT i, ARRAY(SELECT d FROM generate_series(1, 100) AS d WHERE i % d = 0)\n"
               "FROM generate_series(1, 3000) AS i;")
    r.run("W", "CREATE INDEX n_divs ON n USING gin (divs);")
    r.look("SELECT * FROM n WHERE i IN (12, 97, 210);")
    r.look(META)
    r.look("SELECT b AS blkno, flags, nullif(rightlink, 4294967295) AS rightlink\n"
           "FROM generate_series(1, pg_relation_size('n_divs') / 8192 - 1) AS b,\n"
           "     gin_page_opaque_info(get_raw_page('n_divs', b));")
    r.look("SELECT first_tid, nbytes, cardinality(tids) AS n, tids[1:4] AS first_four\n"
           "FROM gin_leafpage_items(get_raw_page('n_divs', 2)) LIMIT 3;")
    r.save("01-gin-pages.txt")
    g = fixture["gin"]
    g["rows"] = [[list(map(int, t.strip("()").split(","))),
                  list(map(int, d.strip("{}").split(",")))]
                 for t, d in r.hidden("SELECT ctid, divs FROM n ORDER BY ctid;")]
    g["pages"] = r.pages("n_divs")

    r.run("W", "VACUUM ANALYZE n;")
    r.run("W", EXPLAIN + "SELECT i FROM n WHERE divs @> '{6, 35}';")
    r.look("SELECT i FROM n WHERE divs @> '{6, 35}' LIMIT 4;")
    r.look("SELECT count(*) FROM n WHERE divs && '{89, 97}';")
    r.run("W", "SET enable_seqscan = off;\n" + EXPLAIN
               + "SELECT i FROM n WHERE divs[1] = 97;")
    r.save("02-gin-search.txt")
    g["contains"] = [[keys, r.tids(f"SELECT ctid FROM n WHERE divs @> '{{{keys}}}' ORDER BY ctid;")]
                     for keys in ("6,35", "1", "97", "64,81")]
    g["overlaps"] = [["89,97", r.tids("SELECT ctid FROM n WHERE divs && '{89,97}' ORDER BY ctid;")]]

    r.run("W", "INSERT INTO n VALUES (3001, '{1}'), (3002, '{1,2,19,38,79}'),\n"
               "  (3003, '{1,3,7,11,13,21,33,39,77,91}');")
    r.look(META)
    r.run("W", EXPLAIN + "SELECT i FROM n WHERE divs @> '{77, 91}';")
    g["added"] = [[list(map(int, t.strip("()").split(","))),
                   list(map(int, d.strip("{}").split(",")))]
                  for t, d in r.hidden("SELECT ctid, divs FROM n WHERE i > 3000 ORDER BY ctid;")]
    g["pending_pages"] = r.pages("n_divs")
    r.run("W", "SELECT gin_clean_pending_list('n_divs');")
    r.look(META)
    g["cleaned_pages"] = r.pages("n_divs")
    r.save("03-gin-pending.txt")

    r.run("W", "CREATE TABLE p (id int4, at point) WITH (autovacuum_enabled = off);\n"
               "CREATE INDEX p_at ON p USING gist (at);")
    r.run("W", "SELECT setseed(0.5);\n"
               "INSERT INTO p SELECT i, point(round((random() * 100)::numeric, 1),\n"
               "                             round((random() * 100)::numeric, 1))\n"
               "FROM generate_series(1, 1000) AS i;")
    r.look("SELECT ctid, keys FROM gist_page_items(get_raw_page('p_at', 0), 'p_at');")
    r.look("SELECT b AS blkno, flags, nullif(rightlink, 4294967295) AS rightlink,\n"
           "       (SELECT count(*) FROM gist_page_items(get_raw_page('p_at', b), 'p_at')) AS items\n"
           "FROM generate_series(0, pg_relation_size('p_at') / 8192 - 1) AS b,\n"
           "     gist_page_opaque_info(get_raw_page('p_at', b));")
    r.look("SELECT ctid, keys FROM gist_page_items(get_raw_page('p_at', 1), 'p_at') LIMIT 2;")
    r.save("04-gist-pages.txt")
    s = fixture["gist"]
    s["rows"] = [[list(map(int, t.strip("()").split(","))), float(x), float(y)]
                 for t, x, y in r.hidden("SELECT ctid, at[0], at[1] FROM p ORDER BY ctid;")]
    s["pages"] = r.pages("p_at")

    r.run("W", "VACUUM ANALYZE p;\nSET enable_bitmapscan = off;")
    for box in BOXES:
        r.run("W", EXPLAIN + f"SELECT * FROM p WHERE at <@ box '{box}';")
    r.run("W", EXPLAIN + "SELECT * FROM p ORDER BY at <-> point '(50,50)' LIMIT 3;")
    r.run("W", "SELECT id, at, at <-> point '(50,50)' AS distance\n"
               "FROM p ORDER BY at <-> point '(50,50)' LIMIT 3;")
    r.save("05-gist-search.txt")
    s["in_box"] = [[box, r.tids(f"SELECT ctid FROM p WHERE at <@ box '{box}' ORDER BY ctid;")]
                   for box in BOXES]
    s["nearest"] = r.tids("SELECT ctid FROM p ORDER BY at <-> point '(50,50)' LIMIT 3;")

    before = r.pages("p_at")
    r.run("W", "INSERT INTO p VALUES (1001, '(62, 22)');")
    r.look("SELECT ctid, keys FROM gist_page_items(get_raw_page('p_at', 0), 'p_at');")
    after = r.pages("p_at")
    assert len(before) == len(after)
    s["new_point"] = [62.0, 22.0]
    s["went_to"] = [b for b in range(1, len(after)) if before[b][20:] != after[b][20:]]
    assert len(s["went_to"]) == 1, s["went_to"]
    s["pages_after"] = after
    r.save("06-gist-insert.txt")

    r.run("W", "CREATE TABLE room_use (during tsrange,\n"
               "  EXCLUDE USING gist (during WITH &&));")
    r.run("W", "INSERT INTO room_use VALUES ('[2026-12-18 10:00, 2026-12-18 12:00)');")
    text = r.session("W").run("INSERT INTO room_use VALUES"
                              " ('[2026-12-18 11:00, 2026-12-18 13:00)');")
    assert "conflicts with existing key" in text, text
    r.save("07-exclusion.txt")
    r.close()

    fixture["server"] = value("SELECT version();")
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=None, separators=(",", ":"))
        f.write("\n")
    c.stop()
    bad = None
    for n, cmd in ((8, "gin"), (9, "gist")):
        run = subprocess.run([sys.executable, "-m", "tinypg", cmd,
                              "tests/fixtures/pg19_gin_gist.json"],
                             cwd=REPO, capture_output=True, text=True)
        out.save(f"{n:02}-tinypg-{cmd}.txt",
                 f"$ python3 -m tinypg {cmd} tests/fixtures/pg19_gin_gist.json\n"
                 f"{run.stdout}{run.stderr}")
        if run.returncode:
            bad = f"tinypg differs: see {n:02}"
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54358)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(os.path.abspath(args.out))
    c = Cluster(os.path.abspath(args.workdir), args.port, SETTINGS)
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
