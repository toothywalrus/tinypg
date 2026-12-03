"""Record lesson 1's evidence from a real PostgreSQL 19 server, in one run.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \
        python3 tools/record_pg19.py --out DIR

Needs psql, pg_controldata and xxd on PATH, a superuser (to read
data_directory), the pageinspect extension in the database, and read access
to the server's data directory. Drops and recreates the table `fruit`.

Writes:
  DIR/NN-*.txt                      psql and shell output, verbatim
  tests/fixtures/pg19_fruit.json    the INSERTs, their xids, pd_lower and
                                    pd_upper after each, and the raw pages
"""

import argparse
import json
import os
import subprocess

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_fruit.json")

INSERTS = [(1, "apple"), (2, "fig"), (3, "banana"), (4, "elderberry"), (5, None)]
BULK = "INSERT INTO fruit SELECT i, 'fruit ' || i FROM generate_series(6, 300) AS i;"


def psql(sql, echo=True, aligned=False):
    """Run sql through psql; with echo, the output shows each query as sent.
    Neither: unaligned values only. aligned: psql's table, no query."""
    flags = ["-e"] if echo else [] if aligned else ["-At"]
    cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1"] + flags
    return subprocess.run(cmd, input=sql, capture_output=True, text=True,
                          check=True).stdout


def shell(command, cwd, env=None):
    """Run a shell command; the record starts with the command line itself."""
    out = subprocess.run(command, shell=True, cwd=cwd, capture_output=True,
                         text=True, check=True, env={**os.environ, **(env or {})})
    return f"$ {command}\n{out.stdout}"


def sql_literal(v):
    return "NULL" if v is None else (repr(v) if isinstance(v, int) else f"'{v}'")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    args = ap.parse_args()
    os.makedirs(args.out, exist_ok=True)

    def save(name, text):
        with open(os.path.join(args.out, name), "w") as f:
            f.write(text)

    def page_hex(blkno):
        return psql(f"SELECT encode(get_raw_page('fruit', {blkno}), 'hex');", echo=False).strip()

    def lower_upper():
        lo, up = psql("SELECT lower, upper FROM page_header(get_raw_page('fruit', 0));",
                      echo=False).strip().split("|")
        return int(lo), int(up)

    psql("DROP TABLE IF EXISTS fruit;", echo=False)
    datadir = psql("SHOW data_directory;", echo=False).strip()
    pgenv = {"PGDATA": datadir}

    # 1. The table is a file.
    save("01-create.txt", psql(
        "CREATE TABLE fruit (id int, name text) WITH (autovacuum_enabled = off);\n"
        "SELECT pg_relation_filepath('fruit');\n"
        "SELECT oid, relfilenode FROM pg_class WHERE relname = 'fruit';\n"
        "SELECT oid FROM pg_database WHERE datname = current_database();\n"))
    path = psql("SELECT pg_relation_filepath('fruit');", echo=False).strip()
    save("02-empty-file.txt", shell(f"wc -c {path}", datadir))

    # 2. The first row: the file grows by one page, still all zeros on disk.
    fixture_inserts = []
    out = ""
    for i, (id_, name) in enumerate(INSERTS):
        sql = f"INSERT INTO fruit VALUES ({id_}, {sql_literal(name)}) RETURNING xmin;\n"
        if i == 0:
            sql += "SELECT pg_relation_size('fruit');\n"
        text = psql(sql)
        xid = int(text.split("\n")[3].strip())       # the one row of RETURNING
        lo, up = lower_upper()
        fixture_inserts.append({"sql": sql.split("\n")[0], "xid": xid,
                                "rows": [[id_, name]], "pd_lower": lo, "pd_upper": up})
        if i == 0:
            save("03-first-insert.txt", text)
            save("04-file-zeros.txt", shell(f"wc -c {path}", datadir)
                 + shell(f"xxd -a {path}", datadir))
            save("05-page-header.txt", psql(
                "SELECT * FROM page_header(get_raw_page('fruit', 0));\n"))
            save("06-header-bytes.txt", psql(
                "SELECT substr(get_raw_page('fruit', 0), 1, 24) AS header,\n"
                "       substr(get_raw_page('fruit', 0), 25, 4) AS lp1;\n"))
            save("07-alignment.txt", shell(
                'pg_controldata "$PGDATA" | grep -i alignment', datadir, pgenv))
        else:
            out += text
    save("08-more-inserts.txt", out)

    # 3. Five rows: line pointers and tuple headers.
    save("09-line-pointers.txt", psql(
        "SELECT lower, upper, prune_xid FROM page_header(get_raw_page('fruit', 0));\n"
        "SELECT lp, lp_off, lp_flags, lp_len FROM heap_page_items(get_raw_page('fruit', 0));\n"))
    save("10-tuples.txt", psql(
        "SELECT lp, t_xmin, t_xmax, t_field3, t_ctid, t_infomask2, t_infomask,\n"
        "       t_hoff, t_bits, t_data\n"
        "FROM heap_page_items(get_raw_page('fruit', 0));\n"))

    # 4. Fill page 0 and spill into page 1. Copy the raw pages before any
    #    SELECT reads the table, since a read can set hint bits.
    save("11-fill.txt", psql(BULK + "\nSELECT pg_relation_size('fruit');\n")
         + shell(f"ls {path}*", datadir))
    bulk_xid = int(psql("SELECT t_xmin FROM heap_page_items(get_raw_page('fruit', 1)) "
                        "WHERE lp = 1;", echo=False))
    fixture_inserts.append({"sql": BULK, "xid": bulk_xid,
                            "rows": [[i, f"fruit {i}"] for i in range(6, 301)],
                            "pd_lower": None, "pd_upper": None})
    pages = [page_hex(0), page_hex(1)]
    nblocks = int(psql("SELECT pg_relation_size('fruit') / 8192;", echo=False))
    assert nblocks == 2, nblocks

    # 5. ctids. This is the first statement that reads the table.
    last = int(psql("SELECT max(lp) FROM heap_page_items(get_raw_page('fruit', 0));",
                    echo=False))
    save("12-ctid.txt", psql(
        f"SELECT ctid, id, name FROM fruit WHERE id IN (1, 2, {last - 1}, {last}, {last + 1});\n"
        f"SELECT * FROM fruit WHERE ctid = '(1,1)';\n"))

    # The same two queries without the echo: the output of the lesson's
    # live SQL box (its setup.sql makes the same table).
    save("16-live-ctid.txt", psql(
        f"SELECT ctid, id, name FROM fruit WHERE id IN (1, 2, {last - 1}, {last}, {last + 1});\n"
        f"SELECT * FROM fruit WHERE ctid = '(1,1)';\n", echo=False, aligned=True))

    # 6. What that read changed on page 0.
    save("13-after-read.txt", psql(
        "SELECT lsn, flags, lower, upper, prune_xid FROM page_header(get_raw_page('fruit', 0));\n"
        "SELECT lp, t_infomask FROM heap_page_items(get_raw_page('fruit', 0)) WHERE lp <= 2;\n")
         + shell(f"ls {path}*", datadir))

    # 7. After a checkpoint the file holds the pages; tinypg can read them.
    psql("CHECKPOINT;", echo=False)
    save("14-checkpoint.txt", shell(f"xxd -l 32 {path}", datadir)
         + shell(f"wc -c {path}", datadir)
         + psql("SELECT checksum FROM page_header(get_raw_page('fruit', 0));\n"))
    save("15-tinypg-inspect.txt", shell(
        f'python3 -m tinypg inspect "$PGDATA/{path}" --limit 5', REPO, pgenv))

    version = psql("SELECT version();", echo=False).strip()
    with open(FIXTURE, "w") as f:
        json.dump({"server": version, "table": "fruit", "types": ["int", "text"],
                   "inserts": fixture_inserts, "pages": pages}, f, indent=1)
        f.write("\n")
    print(f"recorded {len(os.listdir(args.out))} outputs in {args.out}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
