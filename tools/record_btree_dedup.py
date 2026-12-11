"""Record lesson 19's evidence ("Deduplication and bottom-up deletion")
from a PostgreSQL 19 cluster of its own.

    python3 tools/record_btree_dedup.py --out DIR --workdir SCRATCH/rec19 --port 54356

Needs initdb, pg_ctl, psql and pg_waldump of PostgreSQL 19 on PATH (or
--bindir). It deletes WORKDIR, runs initdb there (data checksums, C
locale, UTF8), starts the cluster on PORT with its socket in WORKDIR
only and autovacuum off, never touches any other server, and stops the
cluster at the end. psql runs in WORKDIR, so the files its \\o writes
land there.

W writes, X looks (pageinspect, amcheck), with lesson 17's hidden items()
helper and postings(), which adds a posting list's TID count and last
TID. Each of W's statements that inserts into an index is bracketed by
the WAL insert position before and after it (read without showing), and
pg_waldump lists that index's records in between ($A and $B), cut down
to their descriptions, since the LSNs before them vary from run to run.

  01 table d (heap fillfactor 50), index d_k on a column with 4 values:
     407 rows fill the root leaf, the 408th makes a deduplication pass.
  02 an UPDATE that moves a row to a key whose posting list covers the
     new version's heap TID: a posting list split.
  03 table s, one value 1295 times: nine deduplication passes with the
     single-value strategy, and no split; then the 1296th row splits the
     page (shown, but not in the fixture: tinypg does not split pages
     with posting lists).
  04 table u, 1000 rows, indexes on a and b; UPDATEs of b for a <= 10,
     each its own transaction, add versions to u_a's first leaf until it
     is full; the next UPDATE's first insert makes a bottom-up deletion
     pass.
  05 200 more such UPDATEs: the leaf is cleaned again and again and never
     splits; amcheck on the three indexes.
  06 tinypg's replay (python3 -m tinypg btdedup on the fixture).

Writes:
  DIR/NN-*.txt                          sessions, pg_waldump, tinypg
  tests/fixtures/pg19_btree_dedup.json  each index's pages before its
                                        first step; for each step, its
                                        statements' index inserts (key,
                                        heap TID, and for an UPDATE the
                                        old TID), the index's WAL records
                                        and its pages after the step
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
from record_btree_inserts import masked_hash  # noqa: E402
from record_btree_pages import HELPERS  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_btree_dedup.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "max_wal_size": "4GB",
            "log_timezone": "UTC", "timezone": "UTC"}
POSTINGS = """CREATE FUNCTION postings(rel text, blk int) RETURNS TABLE
  (itemoffset smallint, itemlen smallint, key int, htid tid, ntids int, last tid) AS $$
  SELECT i.itemoffset, i.itemlen, i.key, i.htid,
         cardinality(p.tids), p.tids[cardinality(p.tids)]
  FROM items(rel, blk) i JOIN bt_page_items(rel, blk) p USING (itemoffset)
$$ LANGUAGE sql;"""
NOSCANS = ("SET enable_indexscan = off;\nSET enable_indexonlyscan = off;\n"
           "SET enable_bitmapscan = off;")
COUNTS = "grep -oE 'desc: [A-Z_]+|ndeleted: [0-9]+' | sort | uniq -c"
RUNS = "sed 's/.*desc: //; s/ off: [0-9]*//; s/, blkref.*//' | uniq -c"
CTID = re.compile(r"\((\d+),(\d+)\)")


def wal_records(text):
    """pg_waldump's B-tree records as short canonical lines: type, the
    numbers the description gives, @ the blocks. A DELETE's
    snapshotConflictHorizon is left out: tinypg knows no transaction
    IDs."""
    recs = []
    for line in text.splitlines():
        m = re.search(r"desc: (\S+) ?(.*?)(, blkref.*)?$", line)
        if not m or "rmgr: Btree" not in line:
            continue
        desc = re.sub(r"snapshotConflictHorizon: \d+, ", "", m.group(2))
        nums = " ".join(re.findall(r"\d+", desc))
        blks = ",".join(re.findall(r"blk (\d+)", m.group(3) or ""))
        recs.append(f"{m.group(1)} {nums} @{blks}")
    return recs


def tids(text):
    return [tuple(map(int, m)) for m in CTID.findall(text)]


class Recording(Base):
    def waldump(self, index, start, end, cut):
        """pg_waldump over [start, end), index's records only, piped
        through cut; returns (the shell record, wal_records() of the uncut
        listing)."""
        rel = self.hidden(f"SELECT pg_relation_filepath('{index}');")[0][0]
        node = "1663/" + "/".join(rel.split("/")[1:])
        cmd = f"pg_waldump -p pg_wal -s {start} -e {end} -r Btree -R {node}"
        run = subprocess.run(cmd, shell=True, cwd=self.data, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        shown = subprocess.run(f"{cmd} | {cut}", shell=True, cwd=self.data,
                               capture_output=True, text=True).stdout
        return (f"$ pg_waldump -p pg_wal -s $A -e $B -r Btree -R {node} | {cut}\n{shown}",
                wal_records(run.stdout))

    def stats(self, index, where=""):
        self.look("SELECT blkno, type, live_items, free_size, btpo_prev, btpo_next\n"
                  f"FROM bt_multi_page_stats('{index}', 1, -1){where};")

    def step(self, label, index, sql, statements, cut=RUNS, keep=(0, 1)):
        """W runs sql; statements() then returns, for each transaction it
        was, {"rows": [[key, block, offset], ...] in the order the index
        got them, "old": the rows' old heap TIDs or None,
        "unchanged": the executor's indexUnchanged hint}."""
        start = self.lsn()
        text = self.run("W", sql)
        end = self.lsn()
        shell, recs = self.waldump(index, start, end, cut)
        self.log.append(shell)
        stmts = statements(text)
        pages = self.pages(index)
        wal = {"records": len(recs),
               "sha256": hashlib.sha256("\n".join(recs).encode()).hexdigest(),
               "not_insert_leaf": [r for r in recs if not r.startswith("INSERT_LEAF")]}
        if len(recs) <= 300:
            wal["list"] = recs
        self.steps.append({"label": label, "index": index, "statements": stmts, "wal": wal,
                           "pages": [masked_hash(p) for p in pages],
                           "keep": {str(b): pages[b] for b in keep}})
        return recs


def inserted(rec, table, key, where):
    """The rows an INSERT made, in heap order, which is the order it
    inserted them into the index."""
    def statements(_):
        rows = rec.hidden(f"SELECT {key}, ctid FROM {table} WHERE {where} ORDER BY ctid;")
        return [{"rows": [[int(k), *tids(c)[0]] for k, c in rows], "old": None,
                 "unchanged": False}]
    return statements


def returned(text_of, nrows, unchanged):
    """The rows UPDATE ... RETURNING a, old.ctid, new.ctid printed, nrows
    per statement, in the order the UPDATE processed them."""
    def statements(text):
        lines = [l for l in text_of(text).splitlines() if CTID.search(l)]
        assert len(lines) % nrows == 0, lines
        out = []
        for s in range(0, len(lines), nrows):
            rows, old = [], []
            for line in lines[s:s + nrows]:
                key = int(line.split("|")[0])
                o, n = tids(line)
                rows.append([key, *n])
                old.append(list(o))
            out.append({"rows": rows, "old": old, "unchanged": unchanged})
        return out
    return statements


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    os.chdir(c.dir)
    r = Recording(out, c.data)
    r.hidden("CREATE EXTENSION pageinspect;")
    r.hidden("CREATE EXTENSION amcheck;")
    r.hidden(HELPERS)
    r.hidden(POSTINGS)
    r.log.clear()
    start = {}

    r.run("W", "CREATE TABLE d (id int4, k int4)\n"
               "  WITH (autovacuum_enabled = off, fillfactor = 50);")
    r.run("W", "CREATE INDEX d_k ON d (k);")
    start["d_k"] = r.pages("d_k")
    r.step("fill", "d_k", "INSERT INTO d SELECT i, i % 4 FROM generate_series(1, 407) AS i;",
           inserted(r, "d", "k", "id <= 407"))
    r.stats("d_k")
    recs = r.step("dedup", "d_k", "INSERT INTO d VALUES (408, 0);",
                  inserted(r, "d", "k", "id = 408"), cut="sed 's/.*desc: //'")
    assert [x.split()[0] for x in recs] == ["DEDUP", "INSERT_LEAF"], recs
    r.stats("d_k")
    r.look("SELECT * FROM postings('d_k', 1);")
    r.save("01-dedup.txt")

    recs = r.step("posting-split", "d_k",
                  "UPDATE d SET k = 1 WHERE id = 4 RETURNING k, old.ctid, new.ctid;",
                  returned(lambda t: t, 1, False), cut="sed 's/.*desc: //'")
    assert [x.split()[0] for x in recs] == ["INSERT_POST"], recs
    r.look("SELECT * FROM postings('d_k', 1) WHERE key = 1;")
    r.save("02-posting-split.txt")

    r.run("W", "CREATE TABLE s (k int4) WITH (autovacuum_enabled = off);")
    r.run("W", "CREATE INDEX s_k ON s (k);")
    start["s_k"] = r.pages("s_k")
    recs = r.step("single-value", "s_k", "INSERT INTO s SELECT 7 FROM generate_series(1, 1295);",
                  inserted(r, "s", "k", "true"))
    assert not any(x.startswith("SPLIT") for x in recs), recs
    r.stats("s_k")
    r.look("SELECT * FROM postings('s_k', 1);")
    # One more row splits the page; tinypg does not split pages with posting
    # lists, so this one is the server's only (not in the fixture).
    start_lsn = r.lsn()
    r.run("W", "INSERT INTO s VALUES (7);")
    shell, recs = r.waldump("s_k", start_lsn, r.lsn(),
                            "sed 's/.*desc: //; s/, blkref.*//'")
    r.log.append(shell)
    assert [x.split()[0] for x in recs] == ["SPLIT_R", "NEWROOT"], recs
    r.save("03-single-value.txt")

    r.run("W", "CREATE TABLE u (a int4, b int4) WITH (autovacuum_enabled = off);")
    r.run("W", "INSERT INTO u SELECT i, 0 FROM generate_series(1, 1000) AS i;")
    r.run("W", "CREATE INDEX u_a ON u (a);\nCREATE INDEX u_b ON u (b);")
    start["u_a"] = r.pages("u_a")
    r.stats("u_a")
    r.run("W", NOSCANS)

    def from_file(name):
        def read(_):
            with open(os.path.join(c.dir, name)) as f:
                return f.read()
        return read

    update = "UPDATE u SET b = b + 1 WHERE a <= 10 RETURNING a, old.ctid, new.ctid"
    recs = r.step("versions", "u_a",
                  f"\\o versions.txt\nSELECT '{update}'\nFROM generate_series(1, 4) \\gexec\n\\o",
                  returned(from_file("versions.txt"), 10, True), keep=(0, 1))
    assert set(x.split()[0] for x in recs) == {"INSERT_LEAF"}, recs
    r.stats("u_a", "\nWHERE blkno = 1")
    recs = r.step("bottom-up", "u_a", update + ";", returned(lambda t: t, 10, True),
                  keep=(0, 1))
    assert recs[0].startswith("DELETE") and not any(x.startswith(("SPLIT", "DEDUP"))
                                                    for x in recs), recs
    r.stats("u_a", "\nWHERE blkno = 1")
    r.look("SELECT * FROM items('u_a', 1) WHERE itemoffset <= 12;")
    r.save("04-bottom-up.txt")

    recs = r.step("churn", "u_a",
                  f"\\o churn.txt\nSELECT '{update}'\nFROM generate_series(1, 200) \\gexec\n\\o",
                  returned(from_file("churn.txt"), 10, True), cut=COUNTS, keep=(0, 1))
    assert not any(x.startswith(("SPLIT", "DEDUP")) for x in recs), recs
    r.stats("u_a")
    r.look("SELECT pg_relation_size('u') / 8192 AS heap_pages;")
    r.look("SELECT i, bt_index_parent_check(i::regclass, heapallindexed => true)\n"
           "FROM unnest(ARRAY['d_k', 's_k', 'u_a']) AS i;")
    r.save("05-churn.txt")
    r.close()

    fixture = {"server": value("SELECT version();"), "start": start, "steps": r.steps}
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "btdedup",
                          "tests/fixtures/pg19_btree_dedup.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("06-tinypg-btdedup.txt",
             f"$ python3 -m tinypg btdedup tests/fixtures/pg19_btree_dedup.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 06"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54356)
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
