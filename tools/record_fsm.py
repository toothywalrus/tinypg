"""Record lesson 4's evidence ("The free space map") from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \
        python3 tools/record_fsm.py --out DIR

Needs psql, a superuser, pageinspect in the database, and no other session
in the database holding back VACUUM. Drops and recreates the table cards.

Every psql call is a new backend, which matters here: a backend remembers
the page it last inserted into, and a new one has to ask the free space map.

Writes:
  DIR/NN-*.txt                   psql and shell output, verbatim, ending
                                 with tinypg's comparison against the
                                 fixture just recorded
  tests/fixtures/pg19_fsm.json   the INSERTs, DELETE and VACUUM with their
                                 xids, the ctids the server chose, and the
                                 heap and FSM pages after each step
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Out, columns, psql, raw_pages, shell, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_fsm.json")
ROWS = 260            # 34 rows fill a page: 7 full pages and 22 rows on the 8th
SINGLES = 6           # one-row INSERTs after VACUUM, each in its own session
DELETE = "DELETE FROM cards WHERE id BETWEEN 69 AND 102 OR (id BETWEEN 171 AND 204 AND id % 2 = 1)"

FSM_PAGES = ("SELECT b AS fsm_block, fsm_page_contents(get_raw_page('cards', 'fsm', b))\n"
             "FROM generate_series(0, pg_relation_size('cards', 'fsm') / 8192 - 1) AS b;\n")
HEAP_FREE = ("SELECT b AS blk, lower, upper, upper - lower - 4 AS free, flags\n"
             "FROM generate_series(0, pg_relation_size('cards') / 8192 - 1) AS b,\n"
             "     page_header(get_raw_page('cards', b));\n")
NEXT_SLOTS = ("SELECT string_agg(b || ': ' || substring(fsm_page_contents(get_raw_page('cards', 'fsm', b))"
              " FROM 'fp_next_slot: (\\d+)'), ', ' ORDER BY b) AS fp_next_slot\n"
              "FROM generate_series(0, 2) AS b;\n")
LIVE = ("SELECT pg_relation_size('cards') / 8192 AS heap_pages,\n"
        "       pg_relation_size('cards', 'fsm') / 8192 AS fsm_pages;\n")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    psql("DROP TABLE IF EXISTS cards;", echo=False)
    psql("CREATE EXTENSION IF NOT EXISTS pg_walinspect;", echo=False)
    start_lsn = value("SELECT pg_current_wal_insert_lsn();")

    def snapshot():
        return {"heap": raw_pages("cards"), "fsm": raw_pages("cards", "fsm")}

    # 1. One INSERT of 260 rows, in one session: a page that fills is
    #    recorded in the map before the table grows.
    text = psql("CREATE TABLE cards (id int, body text) WITH (autovacuum_enabled = off);\n")
    sql = (f"WITH ins AS (INSERT INTO cards SELECT i, repeat('x', 200)\n"
           f"             FROM generate_series(1, {ROWS}) AS i RETURNING xmin)\n"
           f"SELECT count(*), min(xmin::text) AS xmin FROM ins;\n")
    t = psql(sql)
    xid = int(t.split("\n")[5].split("|")[1])
    text += t
    out.save("01-insert.txt", text)
    fixture = {"server": value("SELECT version();"), "table": "cards",
               "columns": columns("cards"),
               "bulk": {"sql": sql.strip(), "xid": xid,
                        "rows": [[i, {"repeat": ["x", 200]}] for i in range(1, ROWS + 1)]}}
    fixture["bulk"].update(snapshot())
    out.save("02-pages.txt", psql(
        "SELECT pg_relation_size('cards') / 8192 AS heap_pages,\n"
        "       pg_relation_size('cards', 'fsm') / 8192 AS fsm_pages;\n" + HEAP_FREE))
    out.save("03-fsm.txt", psql(
        "SELECT b AS fsm_block, lower, upper, special\n"
        "FROM generate_series(0, 2) AS b, page_header(get_raw_page('cards', 'fsm', b));\n"
        + FSM_PAGES))
    out.save("10-live.txt", psql(LIVE, echo=False, aligned=True))

    # 2. Empty page 2, half-empty page 5, then VACUUM records every page.
    t = psql(f"WITH d AS ({DELETE} RETURNING id)\n"
             f"SELECT count(*), pg_current_xact_id() AS xid FROM d;\n")
    text = t
    text += psql("VACUUM cards;\n")
    fixture["vacuum"] = {"delete": DELETE, "xid": int(t.split("\n")[4].split("|")[1])}
    fixture["vacuum"].update(snapshot())
    text += psql(HEAP_FREE + FSM_PAGES)
    out.save("04-vacuum.txt", text)

    # 3. One-row INSERTs, each from a new session.
    text = ""
    fixture["singles"] = []
    for k in range(SINGLES):
        row = [1001 + k, {"repeat": ["y", 200]}]
        sql = f"INSERT INTO cards VALUES ({row[0]}, repeat('y', 200)) RETURNING ctid, xmin;\n"
        t = psql(sql)
        ctid, xmin = (c.strip() for c in t.split("\n")[3].split("|"))
        blk, off = ctid.strip("()").split(",")
        fixture["singles"].append({"sql": sql.strip(), "xid": int(xmin), "rows": [row],
                                   "ctid": [int(blk), int(off)],
                                   "fsm": raw_pages("cards", "fsm")})
        text += t + psql(NEXT_SLOTS, echo=False, aligned=True)
    fixture["final_heap"] = raw_pages("cards")
    out.save("05-singles.txt", text)
    out.save("06-after.txt", psql(HEAP_FREE + "SELECT fsm_page_contents(get_raw_page('cards', 'fsm', 2));\n"))

    # The map's pages get a pd_lsn when a change is logged as a hint
    # would be, which data checksums turn on: every WAL record for the
    # cards table's _fsm fork (fork number 1) since the recording began.
    out.save("09-wal.txt", psql(
        "SHOW data_checksums;\n"
        "SELECT end_lsn, record_type, relblocknumber AS fsm_block, block_fpi_length\n"
        f"FROM pg_get_wal_block_info('{start_lsn}', pg_current_wal_insert_lsn())\n"
        "WHERE relfilenode = pg_relation_filenode('cards') AND relforknumber = 1\n"
        "ORDER BY end_lsn;\n"
        "SELECT b AS fsm_block, lsn FROM generate_series(0, 2) AS b,\n"
        "     page_header(get_raw_page('cards', 'fsm', b));\n"))

    # 4. tinypg reads the server's own _fsm file, once a checkpoint has
    #    written it.
    psql("CHECKPOINT;", echo=False)
    path = value("SELECT pg_relation_filepath('cards');")
    out.save("07-tinypg-fsm.txt", shell(f'python3 -m tinypg fsm "$PGDATA/{path}_fsm"', REPO,
                                         {"PGDATA": value("SHOW data_directory;")}))

    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    out.save("08-tinypg-compare.txt", shell(
        "python3 -m tinypg compare tests/fixtures/pg19_fsm.json", REPO))
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
