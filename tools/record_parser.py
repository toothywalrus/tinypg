"""Record lesson 22's evidence ("From text to parse tree") from a PostgreSQL
19 cluster of its own.

    python3 tools/record_parser.py --out DIR --workdir SCRATCH/rec22 --port 54359

Needs initdb, pg_ctl and psql of PostgreSQL 19 on PATH (or --bindir). It
deletes WORKDIR, runs initdb there, starts the cluster on PORT with its
socket in WORKDIR only, never touches any other server, and stops the
cluster at the end. The database has no tables of ours: none is needed.

  01 the raw parse tree of a query on a table that doesn't exist
     (debug_print_raw_parse), and the error that comes after it.
  02 a failed transaction: what is still parsed there. Two statements in
     one message (psql's \\;): an error in the second stops the first too.
  03 precedence, by results and by errors.
  04 keywords: the four categories, and words as names.
  05 tinypg's tokens and tree for the query of 01.
  06 tinypg against the server: the statements in CHOSEN, and RANDOM
     statements made here from a seed, many of them damaged on purpose. The
     server's answers come from its log: the tree, or the syntax error with
     the character it points at.

Writes:
  DIR/NN-*.txt                    the sessions' statements and output
  tests/fixtures/pg19_parser.json the statements and what the server made
                                  of them (a hash of the tree for the
                                  random ones)
"""

import argparse
import hashlib
import json
import os
import random
import re
import subprocess
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Cluster, Out  # noqa: E402
from record_btree_inserts import Recording  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_parser.json")
QUERY = "SELECT name, price * 2 FROM nosuch WHERE price > 10 AND name <> 'x'"
RANDOM = 3000
CHOSEN = [
    QUERY, QUERY + ";", "  SELECT 1 ;; SELECT 2", "", " ; ", "SELECT", "SELECT FROM t",
    "SELECT 1 -- a comment\n + 2 /* and /* a nested */ one */ * 3",
    "SELECT DISTINCT a.x AS y, count(*), f(a, 1.5), f(), s.g(DISTINCT x) FROM s.t a, d.s.u AS b",
    "SELECT -1, - x, -(1), - -1, -1.5, - -2.5, -'1', +1, -2147483648, 2147483647, 1_000, .5, 1., 1e10, 1.5E-3",
    "SELECT 'it''s', '', '-1', '<>', '(a b)', 'a\\b', '\"q\"', '+.5', true, FALSE, NULL",
    "SELECT \"Odd Name\", \"a\"\"b\", Mixed, \"Mixed\", größe, \"1st\" FROM \"T\"",
    "SELECT " + "n" * 70 + ", " + "é" * 40,
    "SELECT x::int, y::text, z::numeric, w::s.mytype, 'a' || 'b'::varying, -1::bigint, x::int::real",
    "SELECT 2 + 3 * 4 ^ 2 - 1, (2 + 3) * 4, 2 ^ 3 ^ 2, -2 ^ 2, 2 - 3 - 4, 1 + -2 * 3",
    "SELECT a AND b AND c, (a AND b) AND c, a AND (b AND c), a OR b AND c OR d, NOT a AND NOT b",
    "SELECT a = b IS NULL, a IS NULL = b, a IS NULL IS NOT NULL, NOT a = b, NOT a IS NULL",
    "SELECT a = b = c", "SELECT a < b < c", "SELECT a = b AND c = d = e", "SELECT a LIKE b LIKE c",
    "SELECT a IN (1) IN (2, 3), a NOT IN (b), a NOT LIKE 'x', a ILIKE b || c, NOT a NOT IN (1)",
    "SELECT a=-1, a<-1, a@-1, a+-1, a!=b, a<>b, @ -5, ~ 1 & 3, a |/ b, 1--1",
    "SELECT * FROM a JOIN b ON a.i = b.i LEFT JOIN c ON true, d CROSS JOIN e",
    "SELECT * FROM a JOIN b JOIN c ON x ON y FULL OUTER JOIN d ON z", "SELECT * FROM a JOIN b",
    "SELECT t.*, * FROM t WHERE x > 1 GROUP BY a, b HAVING sum(x) > 1"
    " ORDER BY a DESC NULLS LAST, 2, c ASC, d NULLS FIRST LIMIT 10 OFFSET 5",
    "SELECT 1 OFFSET 2 LIMIT 3", "SELECT 1 LIMIT 1 LIMIT 2",
    "SELECT a b, 1 user, 2 AS select, 3 name, x value FROM t", "SELECT a from", "SELECT a order FROM t",
    "SELECT 1 month", "SELECT user.x FROM t", "SELECT left, right FROM t", "SELECT left(a, 1)",
    "SELECT x FROM user", "SELECT x FROM value, name n, int", "SELECT int, text FROM t",
    "SELECT name, price, FROM t", "SELECT (1 + 2", "SELECT 1 + ", "SELECT 1 WHERE", "SELECT f(1,)",
    "SELECT 123abc", "SELECT 1.5x", "SELECT 1e+", "SELECT 'abc", "SELECT \"abc", "SELECT \"\"",
    "SELECT 1 /* never closed", "SELECT a FROM t WHERE x = 'é' AND AND y", "FOO 1", "SELECT @ FROM t",
    "SELECT a, b c d FROM t", "SELECT 1 {", "SELECT a.b.c.d, a.select", "SELECT a.1",
    "SELECT 1 or, 2 AND, 3 is, 4 like FROM t", "SELECT 1 OR 2 AND, 3", "SELECT 1 AND 2 AND, 3", "SELECT 1 not",
    "SELECT 1 AS not", "SELECT 1 AS not in", "SELECT a ORDER BY b NULLS", "SELECT nulls FROM first",
    "SELECT a FROM JOIN b", "SELECT a FROM left", "SELECT -true, -NULL",
]


# -- random statements --

def expression(r, depth):
    if depth == 0 or r.random() < 0.15:
        return r.choice(["a", "b", "t.x", "Price", '"B c"', "1", "2", "10", "1.5", "'s'", "'it''s'",
                         "NULL", "true", "false", "count(*)", "now()", "3000000000", "name"]).split("~")
    e = lambda: expression(r, depth - 1)  # noqa: E731
    k = r.random()
    if k < 0.50:
        return e() + [r.choice(["+", "-", "*", "/", "%", "^", "=", "<", ">", "<=", ">=", "<>", "!=",
                                "||", "&", "->", "AND", "OR", "AND", "OR", "LIKE", "NOT LIKE"])] + e()
    if k < 0.62:
        return [r.choice(["-", "NOT", "-", "NOT", "+", "~"])] + e()
    if k < 0.74:
        return ["("] + e() + [")"]
    if k < 0.80:
        return e() + r.choice([["IS", "NULL"], ["IS", "NOT", "NULL"]])
    if k < 0.86:
        return e() + r.choice([["IN"], ["NOT", "IN"]]) + ["("] + e() + [","] + e() + [")"]
    if k < 0.92:
        return e() + ["::", r.choice(["int", "text", "numeric", "s.t"])]
    return [r.choice(["f", "lower", "s.f"]), "("] + e() + r.choice([[], [","] + e()]) + [")"]


def statement(r):
    e = lambda: expression(r, r.randint(0, 3))  # noqa: E731
    out = ["SELECT"] + (["DISTINCT"] if r.random() < 0.1 else [])
    for i in range(r.randint(1, 3)):
        out += [","] * (i > 0) + e() + r.choice([[], [], ["AS", "k"], ["k"]])
    if r.random() < 0.8:
        out += ["FROM", "t"] + r.choice([[], ["u"], [",", "v"], ["JOIN", "w", "ON"] + e(),
                                         ["LEFT", "JOIN", "w", "AS", "z", "ON"] + e()])
    for p, words in ((0.5, ["WHERE"]), (0.15, ["GROUP", "BY"]), (0.1, ["HAVING"]),
                     (0.25, ["ORDER", "BY"]), (0.15, ["LIMIT"]), (0.1, ["OFFSET"])):
        if r.random() < p:
            out += words + e()
            if words[0] == "ORDER":
                out += r.choice([[], ["DESC"], ["ASC", "NULLS", "FIRST"]])
    for _ in range(r.choice([0, 0, 0, 1, 1, 2])):          # damage it
        i = r.randrange(1, len(out))
        what = r.random()
        if what < 0.4:
            del out[i]
        elif what < 0.7:
            out.insert(i, r.choice(out))
        else:
            j = r.randrange(1, len(out))
            out[i], out[j] = out[j], out[i]
        if len(out) < 2:
            break
    return " ".join(out)


# -- the server's answers --

def answers(c, statements):
    """What raw_parser() made of each text: a list of trees, or an error
    with the character it points at. The texts go through psql -c, which
    sends each unchanged, with a marker before each."""
    got = {}
    env = {**os.environ, "PGOPTIONS": "-c debug_print_raw_parse=on -c debug_pretty_print=off"
                                      " -c log_min_error_statement=panic"}
    for first in range(0, len(statements), 200):
        offset = c.log_size()
        args = []
        for i, s in enumerate(statements[first:first + 200], first):
            args += ["-c", f"SELECT '@@{i}@@'", "-c", s]
        subprocess.run(["psql", "-X", *args], capture_output=True, env=env)
        entries = re.split(r"\n(?!\t)", c.log_since(offset))
        at = None
        for head, detail in zip(entries, entries[1:] + [""]):
            if head.startswith("LOG:  raw parse tree:"):
                text = " ".join(detail.removeprefix("DETAIL:  ").split("\n\t")).strip()
                if m := re.search(r'"@@(\d+)@@"', text):
                    at = int(m[1])
                    got[at] = {"trees": "<>"}
                else:
                    got[at] = {"trees": text}
            elif at is not None and got[at] == {"trees": "<>"}:
                if m := re.match(r"ERROR:  (.*) at character (\d+)$", head, re.S):
                    got[at] = {"error": m[1].replace("\n\t", "\n"), "character": int(m[2])}
    assert len(got) == len(statements), (len(got), len(statements))
    return [got[i] for i in range(len(statements))]


def attempt(c, out):
    c.initdb()
    c.start()
    c.use()
    r = Recording(out, c.data)
    w = r.session("W")

    def save(name):
        out.save(name, "\n".join(r.log))
        r.log.clear()

    w.run("SET debug_pretty_print = off;", shown=False)
    w.run("SET client_min_messages = log;", shown=False)
    w.run("SET debug_print_raw_parse = on;")
    w.run(QUERY + ";")
    save("01-raw-tree.txt")
    w.run("SET debug_print_raw_parse = off;\nSET client_min_messages = notice;", shown=False)

    w.run("BEGIN;")
    w.run("SELECT 1 / 0;")
    w.run("SELECT 1;")
    w.run("SELECT 1 +;")
    w.run("ROLLBACK;")
    w.run("SELECT 1 \\; SELECT 2;")
    w.run("SELECT 1 \\; SELECT 2 +;")
    save("02-failed-transaction.txt")

    w.run("SELECT 2 + 3 * 4 AS a, 2 ^ 3 ^ 2 AS b, -2 ^ 2 AS c, NOT 1 = 2 AS d;")
    w.run("SELECT 1 < 2 < 3;")
    w.run("SELECT (1 < 2) < 3;")
    save("03-precedence.txt")

    w.run("SELECT catdesc, count(*) FROM pg_get_keywords() GROUP BY catdesc ORDER BY 2 DESC;")
    w.run("SELECT word, catdesc, baredesc FROM pg_get_keywords()\n"
          "WHERE word IN ('name', 'int', 'left', 'user', 'month');")
    w.run("SELECT 1 AS user, 2 user, 3 name;")
    w.run("SELECT 1 month;")
    w.run("SELECT 1 or, 2 and;")
    w.run("SELECT * FROM user;")
    w.run("SELECT relname\n  relkind\nFROM pg_class WHERE oid = 'pg_class'::regclass;")
    save("04-keywords.txt")
    r.close()

    rnd = random.Random(22)
    made = sorted({statement(rnd) for _ in range(RANDOM)})
    fixture = {"chosen": [[s, a] for s, a in zip(CHOSEN, answers(c, CHOSEN))], "random": []}
    for s, a in zip(made, answers(c, made)):
        if "trees" in a:
            a = {"sha256": hashlib.sha256(a["trees"].encode()).hexdigest()[:16]}
        fixture["random"].append([s, a])
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, ensure_ascii=False, indent=None, separators=(",", ":"))
        f.write("\n")
    c.stop()
    bad = None
    for n, name, cmd in ((5, "tinypg-tree", ["parse", "--tokens", QUERY]),
                         (6, "tinypg-compare", ["compare-parser", "tests/fixtures/pg19_parser.json"])):
        run = subprocess.run([sys.executable, "-m", "tinypg", *cmd], cwd=REPO,
                             capture_output=True, text=True)
        shown = " ".join(f'"{a}"' if " " in a else a for a in cmd)
        out.save(f"{n:02}-{name}.txt", f"$ python3 -m tinypg {shown}\n{run.stdout}{run.stderr}")
        if run.returncode:
            bad = f"tinypg differs: see {n:02}"
    return bad


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    ap.add_argument("--workdir", required=True, help="the throwaway cluster's directory"
                    " (deleted first)")
    ap.add_argument("--port", type=int, default=54359)
    ap.add_argument("--bindir", default="", help="PostgreSQL 19's bin directory, if not on PATH")
    args = ap.parse_args()
    if args.bindir:
        os.environ["PATH"] = args.bindir + os.pathsep + os.environ["PATH"]
    os.environ["PGTZ"] = "UTC"
    out = Out(os.path.abspath(args.out))
    c = Cluster(os.path.abspath(args.workdir), args.port)
    try:
        why = attempt(c, out)
    except BaseException:
        subprocess.run(["pg_ctl", "-D", c.data, "stop", "-m", "immediate"], capture_output=True)
        raise
    if why:
        sys.exit(why)
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
