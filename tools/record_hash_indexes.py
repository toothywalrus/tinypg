"""Record lesson 20's evidence ("Hash indexes") from a PostgreSQL 19
cluster of its own.

    python3 tools/record_hash_indexes.py --out DIR --workdir SCRATCH/rec20 --port 54357

Needs initdb, pg_ctl, psql and pg_waldump of PostgreSQL 19 on PATH (or
--bindir). It deletes WORKDIR, runs initdb there (data checksums, C
locale, UTF8), starts the cluster on PORT with its socket in WORKDIR only
and autovacuum off, never touches any other server, and stops the cluster
at the end.

W writes, X only looks, with pageinspect and one helper, hash_pages(rel):
a row for every page after the metapage.

  01 table t and an empty hash index on it: the metapage and the pages.
  02 ids 1 to 614, which fills two buckets to the target, then 615: the
     first split, and its WAL.
  03 616 to 921, where bucket 1 gets an overflow page, then 922: bucket 1
     splits and the page is freed. Then 923 to 2600, up to nine buckets.
  04 the items of one page, the hash of one key, and a lookup.
  05 table s: 2,000 rows with one key, all in one bucket.
  06 two keys with the same hash, and the recheck; what a hash index
     cannot do; its size next to a B-tree's, for long and short keys.
  07 tinypg's replay (python3 -m tinypg hash on the fixture).

Writes:
  DIR/NN-*.txt                   the sessions' statements and their output
  tests/fixtures/pg19_hash.json  for t and s: the empty index's pages, and
                                 per step the rows and TIDs, the index's WAL
                                 records and its pages after the step
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out, value  # noqa: E402
from record_btree_inserts import Recording as Base  # noqa: E402
from record_btree_inserts import masked_hash, runs  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_hash.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "max_wal_size": "4GB",
            "log_timezone": "UTC", "timezone": "UTC"}
HELPER = """CREATE FUNCTION hash_pages(rel text) RETURNS TABLE
  (blkno int, type text, bucket bigint, items int, free int, prev bigint, next bigint, flag int)
AS $$
DECLARE p bytea;
BEGIN
  FOR b IN 1 .. pg_relation_size(rel) / 8192 - 1 LOOP
    blkno := b;
    p := get_raw_page(rel, b);
    type := hash_page_type(p);
    bucket := NULL; items := NULL; free := NULL; prev := NULL; next := NULL; flag := NULL;
    IF type IN ('bucket', 'overflow') THEN
      SELECT hasho_bucket, live_items, free_size, hasho_prevblkno,
             nullif(hasho_nextblkno, 4294967295), hasho_flag
      INTO bucket, items, free, prev, next, flag FROM hash_page_stats(p);
    END IF;
    RETURN NEXT;
  END LOOP;
END $$ LANGUAGE plpgsql;"""
META = ("SELECT ntuples, ffactor, maxbucket, highmask, lowmask, ovflpoint, firstfree,\n"
        "       spares[1:{n}] AS spares, mapp[1:1] AS mapp\n"
        "FROM hash_metapage_info(get_raw_page('{rel}', 0));")


def wal_records(text):
    """pg_waldump's hash records as "TYPE details @blocks"."""
    recs = []
    for line in text.splitlines():
        m = re.search(r"desc: (\S+) ?(.*?),? blkref (.*)$", line.replace(", blkref", " blkref"))
        assert m and "rmgr: Hash" in line, line
        details = m.group(2).strip()
        blks = ",".join(re.findall(r"blk (\d+)", m.group(3)))
        recs.append(f"{m.group(1)} {details} @{blks}".replace("  ", " "))
    return recs


class Recording(Base):
    def waldump(self, index, start, end, cut):
        rel = self.hidden(f"SELECT pg_relation_filepath('{index}');")[0][0]
        node = "1663/" + "/".join(rel.split("/")[1:])
        cmd = f"pg_waldump -p pg_wal -s {start} -e {end} -r Hash -R {node}"
        run = subprocess.run(cmd, shell=True, cwd=self.data, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        shown = subprocess.run(f"{cmd} | {cut}", shell=True, cwd=self.data,
                               capture_output=True, text=True).stdout
        return (f"$ pg_waldump -p pg_wal -s $A -e $B -r Hash -R {node} | {cut}\n{shown}",
                wal_records(run.stdout))

    def step(self, label, table, sql, where, cut=None):
        """W inserts rows; the fixture gets their keys and TIDs in heap
        order, which is the order they went into the index."""
        index = f"{table}_id"
        start = self.lsn()
        self.run("W", sql)
        end = self.lsn()
        shell, recs = self.waldump(index, start, end, cut or "cat")
        if cut:
            self.log.append(shell)
        rows = self.hidden(f"SELECT id, ctid FROM {table} WHERE {where} ORDER BY ctid;")
        keys = [int(k) for k, _ in rows]
        first, n = keys[0], len(keys)
        assert keys in ([first] * n, list(range(first, first + n)))
        tids = [tuple(map(int, c.strip("()").split(","))) for _, c in rows]
        pages = self.pages(index)
        self.steps.append({
            "label": label, "table": table, "first": first, "same_key": n > 1 and keys[1] == first,
            "tids": runs(tids),
            "wal": {"records": len(recs),
                    "sha256": hashlib.sha256("\n".join(recs).encode()).hexdigest(),
                    "not_insert": [r for r in recs if not r.startswith("INSERT ")]},
            "pages": [masked_hash(p) for p in pages]})
        return recs

    def show(self, table, nspares):
        self.look(META.format(rel=f"{table}_id", n=nspares))
        self.look(f"SELECT * FROM hash_pages('{table}_id');")


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    os.chdir(c.dir)
    r = Recording(out, c.data)
    r.hidden("CREATE EXTENSION pageinspect;")
    r.hidden(HELPER)
    r.log.clear()
    nodetail = "sed 's/.*desc: //; s/rel [0-9/]* //g' | grep -v '^INSERT'"
    start = {}

    r.run("W", "CREATE TABLE t (id int4) WITH (autovacuum_enabled = off);")
    # PostgreSQL assumes ten pages of rows for a table that was never
    # vacuumed, and would start with eight buckets.
    r.run("W", "VACUUM t;")
    r.run("W", "CREATE INDEX t_id ON t USING hash (id);")
    start["t"] = r.pages("t_id")
    r.show("t", 2)
    r.save("01-empty.txt")

    r.step("to 614", "t", "INSERT INTO t SELECT generate_series(1, 614);", "id <= 614")
    r.look("SELECT * FROM hash_pages('t_id');")
    r.step("615", "t", "INSERT INTO t VALUES (615);", "id = 615",
           cut="sed 's/.*desc: //; s/rel [0-9/]* //g'")
    r.show("t", 3)
    r.save("02-first-split.txt")

    r.step("to 921", "t", "INSERT INTO t SELECT generate_series(616, 921);",
           "id BETWEEN 616 AND 921", cut=nodetail)
    r.show("t", 3)
    r.step("922", "t", "INSERT INTO t VALUES (922);", "id = 922",
           cut="sed 's/.*desc: //; s/rel [0-9/]* //g'")
    r.show("t", 3)
    r.look("SELECT * FROM hash_bitmap_info('t_id', 6);")
    r.save("03-overflow.txt")
    r.step("to 2600", "t", "INSERT INTO t SELECT generate_series(923, 2600);",
           "id BETWEEN 923 AND 2600", cut=nodetail + " | cut -d' ' -f1-3 | sort | uniq -c")
    r.show("t", 5)
    r.save("04-nine-buckets.txt")

    r.look("SELECT id, hashint4(id), to_hex(hashint4(id)) AS hex,\n"
           "       hashint4(id) & 15 AS low4, hashint4(id) & 7 AS low3\n"
           "FROM unnest(ARRAY[1, 2, 3, 615, 2600]) AS id;")
    r.look("SELECT * FROM hash_page_items(get_raw_page('t_id', 2)) LIMIT 4;")
    r.run("W", "SET enable_seqscan = off;\nSET enable_bitmapscan = off;")
    r.run("W", "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF)\n"
               "SELECT * FROM t WHERE id = 2600;")
    r.save("05-lookup.txt")

    r.run("W", "CREATE TABLE s (id int4) WITH (autovacuum_enabled = off);")
    r.run("W", "VACUUM s;")
    r.run("W", "CREATE INDEX s_id ON s USING hash (id);")
    start["s"] = r.pages("s_id")
    r.step("one key", "s", "INSERT INTO s SELECT 7 FROM generate_series(1, 2000);", "true",
           cut=nodetail + " | cut -d' ' -f1 | sort | uniq -c")
    r.show("s", 4)
    r.save("06-one-key.txt")

    r.run("W", "CREATE TABLE w (word text);\n"
               "INSERT INTO w SELECT 'w' || i FROM generate_series(1, 200000) AS i;\n"
               "CREATE INDEX w_word ON w USING hash (word);\nANALYZE w;")
    r.run("W", "SELECT hashtext(word), count(*), min(word), max(word)\n"
               "FROM w GROUP BY 1 HAVING count(*) > 1 ORDER BY min(word) LIMIT 2;")
    pair = r.hidden("SELECT min(word), max(word) FROM w GROUP BY hashtext(word)\n"
                    "HAVING count(*) > 1 ORDER BY min(word) LIMIT 1;")
    assert pair, "no two words with the same hash"
    r.run("W", "EXPLAIN (ANALYZE, COSTS OFF, TIMING OFF, SUMMARY OFF)\n"
               f"SELECT * FROM w WHERE word = '{pair[0][0]}';")
    r.save("07-recheck.txt")

    for sql in ("CREATE UNIQUE INDEX ON t USING hash (id);",
                "CREATE INDEX ON t USING hash (id, id);",
                "CREATE INDEX ON t USING hash (id) INCLUDE (id);"):
        text = r.session("W").run(sql)
        assert "ERROR" in text, text
    r.run("W", "SET enable_seqscan = on;\n"
               "EXPLAIN (COSTS OFF) SELECT * FROM t WHERE id > 2598;")
    r.run("W", "CREATE TABLE u (id int4, url text);\n"
               "INSERT INTO u SELECT i, 'https://example.com/a/rather/long/path/' || md5(i::text)\n"
               "FROM generate_series(1, 200000) AS i;\n"
               "CREATE INDEX u_id_b ON u (id);\nCREATE INDEX u_id_h ON u USING hash (id);\n"
               "CREATE INDEX u_url_b ON u (url);\nCREATE INDEX u_url_h ON u USING hash (url);")
    r.look("SELECT relname, pg_size_pretty(pg_relation_size(oid)) AS size\n"
           "FROM pg_class WHERE relname ~ '^u_' ORDER BY relname;")
    r.look("SELECT maxbucket + 1 AS buckets, ntuples / (maxbucket + 1) AS per_bucket\n"
           "FROM hash_metapage_info(get_raw_page('u_url_h', 0));")
    r.run("W", "ANALYZE u;\nREINDEX INDEX u_id_h;\nREINDEX INDEX u_url_h;")
    r.look("SELECT relname, pg_size_pretty(pg_relation_size(oid)) AS size\n"
           "FROM pg_class WHERE relname ~ '^u_' ORDER BY relname;")
    r.look("SELECT maxbucket + 1 AS buckets, ntuples / (maxbucket + 1) AS per_bucket\n"
           "FROM hash_metapage_info(get_raw_page('u_url_h', 0));")
    r.save("08-limits-and-size.txt")
    r.close()

    fixture = {"server": value("SELECT version();"), "start": start, "steps": r.steps}
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "hash", "tests/fixtures/pg19_hash.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("09-tinypg-hash.txt",
             f"$ python3 -m tinypg hash tests/fixtures/pg19_hash.json\n{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 09"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54357)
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
