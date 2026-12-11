"""Record lesson 18's evidence ("Inserting into a B-tree, and splitting
its pages") from a PostgreSQL 19 cluster of its own.

    python3 tools/record_btree_inserts.py --out DIR --workdir SCRATCH/rec18 --port 54355

Needs initdb, pg_ctl, psql and pg_waldump of PostgreSQL 19 on PATH (or
--bindir). It deletes WORKDIR, runs initdb there (data checksums, C
locale, UTF8), starts the cluster on PORT with its socket in WORKDIR
only and autovacuum off, never touches any other server, and stops the
cluster at the end.

W writes, X looks (pageinspect, amcheck), as in lesson 17, with the same
hidden items() helper. Each of W's inserts is bracketed by the WAL insert
position before and after it (read without showing), so that pg_waldump
can list the B-tree records it wrote: $A and $B in the listings are
those two positions. pg_waldump runs in the data directory, and each
line is cut down to its description (or counted), since the LSNs and
lengths before it vary from run to run.

  01 an empty table and CREATE INDEX: the metapage names no root.
  02 one row, then 406 more: the first insert made the root, a leaf;
     the 407 keys fill it.
  03 one more row: the root leaf splits, and a new root goes above it.
  04 149,370 rows in all, ascending: the leaves split at the right end,
     until the root (level 1) splits too and a root at level 2 appears.
  05 41 odd keys into one leaf in the middle: a split that is not at the
     right end, and the downlink it adds; then amcheck.
  06 tinypg's replay (python3 -m tinypg btinsert on the fixture).

Writes:
  DIR/NN-*.txt                            sessions, pg_waldump, tinypg
  tests/fixtures/pg19_btree_inserts.json  for each of W's inserts: its
                                          keys, its rows' heap TIDs, its
                                          B-tree WAL records, and the
                                          index's pages after it
"""

import argparse
import hashlib
import json
import os
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Live, Out, value  # noqa: E402
from record_btree_pages import HELPERS  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_btree_inserts.json")
SETTINGS = {"autovacuum": "off", "checkpoint_timeout": "1d", "max_wal_size": "4GB",
            "log_timezone": "UTC", "timezone": "UTC"}
STATS = ("SELECT blkno, type, live_items, free_size, btpo_prev, btpo_next,\n"
         "       btpo_level, btpo_flags\n"
         "FROM bt_multi_page_stats('t_id', 1, -1)")
# The pages kept whole in the fixture (all others as a hash), after each step.
KEEP = {"one": [0, 1], "fill": [0, 1], "first-split": [0, 1, 2, 3],
        "ascending": [0, 3, 411, 412], "middle": [3, 206, 207, 413]}


def wal_records(text):
    """pg_waldump's B-tree records, each as a short canonical line: the
    record type, the numbers its description gives, and the blocks it
    touched, in blkref order."""
    recs = []
    for line in text.splitlines():
        m = re.search(r"desc: (\S+) ?(.*?)(, blkref.*)?$", line)
        if not m or "rmgr: Btree" not in line:
            continue
        nums = " ".join(re.findall(r"\d+", re.sub(r"blkref.*", "", m.group(2))))
        blks = ",".join(re.findall(r"blk (\d+)", m.group(3) or ""))
        recs.append(f"{m.group(1)} {nums} @{blks}")
    return recs


def masked_hash(hexpage):
    data = bytes.fromhex(hexpage)
    return hashlib.sha256(bytes(10) + data[10:]).hexdigest()


class Recording:
    def __init__(self, out, data):
        self.out = out
        self.data = data
        self.log = []
        self.sessions = {}
        self.steps = []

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

    def lsn(self):
        return self.hidden("SELECT pg_current_wal_insert_lsn();")[0][0]

    def waldump(self, start, end, cut="sed 's/.*desc: //'"):
        """pg_waldump over [start, end), B-tree records only, piped through
        cut; returns (the shell record, the records as wal_records() reads
        them from the uncut listing)."""
        cmd = f"pg_waldump -p pg_wal -s {start} -e {end} -r Btree"
        run = subprocess.run(cmd, shell=True, cwd=self.data, capture_output=True, text=True)
        assert run.returncode == 0, run.stderr
        shown = subprocess.run(f"{cmd} | {cut}", shell=True, cwd=self.data,
                               capture_output=True, text=True).stdout
        return f"$ pg_waldump -p pg_wal -s $A -e $B -r Btree | {cut}\n{shown}", \
            wal_records(run.stdout)

    def pages(self, rel):
        n = int(self.hidden(f"SELECT pg_relation_size('{rel}') / 8192;")[0][0])
        return [self.hidden(f"SELECT encode(get_raw_page('{rel}', {b}), 'hex');")[0][0]
                for b in range(n)]

    def insert(self, label, first, last, odd=False, show_wal=True, cut="sed 's/.*desc: //'"):
        """W inserts 2 * i (+ 1 if odd) for i from first to last, in one
        statement; the step goes into the fixture."""
        expr = "2 * i + 1" if odd else "2 * i"
        start = self.lsn()
        if first == last:
            self.run("W", f"INSERT INTO t VALUES ({2 * first + (1 if odd else 0)});")
        else:
            self.run("W", f"INSERT INTO t SELECT {expr} FROM generate_series({first}, {last}) AS i;")
        end = self.lsn()
        shell, recs = self.waldump(start, end, cut)
        if show_wal:
            self.log.append(shell)
        keys = [2 * i + (1 if odd else 0) for i in range(first, last + 1)]
        rows = self.hidden("SELECT id, ctid FROM t WHERE id BETWEEN "
                           f"{keys[0]} AND {keys[-1]} AND id % 2 = {1 if odd else 0} ORDER BY ctid;")
        ids = [int(i) for i, _ in rows]
        assert ids == keys, "rows are not in key order in the heap"
        tids = [tuple(map(int, c.strip("()").split(","))) for _, c in rows]
        pages = self.pages("t_id")
        self.steps.append({
            "label": label, "first": first, "last": last, "odd": odd,
            "tids": runs(tids),
            "wal": {"records": len(recs),
                    "sha256": hashlib.sha256("\n".join(recs).encode()).hexdigest(),
                    "not_insert_leaf": [r for r in recs if not r.startswith("INSERT_LEAF")]},
            "pages": [masked_hash(p) for p in pages],
            "keep": {str(b): pages[b] for b in KEEP[label]},
        })
        return recs

    def save(self, name):
        self.out.save(name, "".join(self.log))
        self.log.clear()

    def close(self):
        for s in self.sessions.values():
            s.close()


def runs(tids):
    """Heap TIDs as runs [block, first offset, count] of consecutive
    offsets on one block."""
    out = []
    for blk, off in tids:
        if out and out[-1][0] == blk and out[-1][1] + out[-1][2] == off:
            out[-1][2] += 1
        else:
            out.append([blk, off, 1])
    return out


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out, c.data)
    r.hidden("CREATE EXTENSION pageinspect;")
    r.hidden("CREATE EXTENSION amcheck;")
    r.hidden(HELPERS)
    r.log.clear()

    r.run("W", "CREATE TABLE t (id int4 NOT NULL) WITH (autovacuum_enabled = off);")
    r.run("W", "CREATE INDEX t_id ON t (id);")
    r.look("SELECT pg_relation_size('t_id');")
    r.look("SELECT root, level, fastroot, fastlevel FROM bt_metap('t_id');")
    r.save("01-empty.txt")
    empty = r.pages("t_id")

    r.insert("one", 1, 1)
    r.look("SELECT root, level, fastroot, fastlevel FROM bt_metap('t_id');")
    r.look(STATS + ";")
    r.insert("fill", 2, 407, cut="grep -o 'desc: [A-Z_]*' | sort | uniq -c")
    r.look(STATS + ";")
    r.save("02-fill.txt")

    recs = r.insert("first-split", 408, 408)
    assert [x.split()[0] for x in recs] == ["SPLIT_R", "NEWROOT"], recs
    r.look("SELECT root, level, fastroot, fastlevel FROM bt_metap('t_id');")
    r.look(STATS + ";")
    r.look("SELECT * FROM items('t_id', 3);")
    r.look("SELECT * FROM items('t_id', 1) WHERE itemoffset <= 2 OR itemoffset >= 366;")
    r.look("SELECT * FROM items('t_id', 2) WHERE itemoffset <= 2 OR itemoffset >= 41;")
    r.save("03-first-split.txt")

    r.insert("ascending", 409, 149370,
             cut="grep -oE 'desc: [A-Z_]+( level: [0-9]+)?' | sort | uniq -c")
    r.look("SELECT root, level, fastroot, fastlevel FROM bt_metap('t_id');")
    r.look("SELECT btpo_level, type, count(*), sum(live_items) AS items,\n"
           "       min(free_size), max(free_size)\n"
           "FROM bt_multi_page_stats('t_id', 1, -1)\nGROUP BY 1, 2 ORDER BY 1, 2;")
    r.look("SELECT * FROM items('t_id', 412);")
    r.look(STATS + "\nWHERE btpo_level > 0;")
    r.look("SELECT * FROM items('t_id', 3) WHERE itemoffset <= 3 OR itemoffset >= 285;")
    r.look("SELECT * FROM items('t_id', 411) WHERE itemoffset <= 3;")
    r.save("04-ascending.txt")

    r.look("SELECT * FROM items('t_id', 206) WHERE itemoffset <= 2 OR itemoffset >= 367;")
    recs = r.insert("middle", 74665, 74705, odd=True,
                    cut="sed 's/.*desc: //' | grep -v '^INSERT_LEAF'")
    assert sum(x.startswith("SPLIT") for x in recs) == 1, recs
    r.look(STATS + "\nWHERE blkno IN (206, 207, 413, 3);")
    r.look("SELECT * FROM items('t_id', 206) WHERE itemoffset <= 2 OR itemoffset >= 203;")
    r.look("SELECT * FROM items('t_id', 413) WHERE itemoffset <= 2 OR itemoffset >= 204;")
    r.look("SELECT * FROM items('t_id', 3) WHERE itemoffset BETWEEN 205 AND 208;")
    r.look("SELECT bt_index_parent_check('t_id', heapallindexed => true);")
    r.save("05-middle.txt")
    r.close()

    fixture = {"server": value("SELECT version();"), "empty": empty, "steps": r.steps}
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    c.stop()
    run = subprocess.run([sys.executable, "-m", "tinypg", "btinsert",
                          "tests/fixtures/pg19_btree_inserts.json"],
                         cwd=REPO, capture_output=True, text=True)
    out.save("06-tinypg-btinsert.txt",
             f"$ python3 -m tinypg btinsert tests/fixtures/pg19_btree_inserts.json\n"
             f"{run.stdout}{run.stderr}")
    return None if run.returncode == 0 else "tinypg's replay differs: see 06"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54355)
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
