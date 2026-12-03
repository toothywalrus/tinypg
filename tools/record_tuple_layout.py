"""Record lesson 2's evidence ("Inside a tuple") from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \
        python3 tools/record_tuple_layout.py --out DIR

Needs psql, a superuser, pageinspect in the database, and read access to
the data directory. Drops and recreates the tables ib, bi, mixed, sorted,
nulls, nine, every, notes, packed and plain.

Writes:
  DIR/NN-*.txt                       psql and shell output, verbatim
  tests/fixtures/pg19_layout.json    each table's columns, its INSERTs and
                                     their xids, and its raw pages
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pgrec import REPO, Out, columns, psql, raw_pages, shell, value  # noqa: E402
from tinypg.types import literal  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_layout.json")
OPTS = " WITH (autovacuum_enabled = off)"
TABLES = ["ib", "bi", "mixed", "sorted", "nulls", "nine", "every", "notes", "packed", "plain"]

# One row of every fixed-length type tinypg has, and a short text.
EVERY = [True, 7, 1000, 1234567890123, 1.5, -0.25, "2026-12-03",
         "2026-12-03 12:34:56.789", "a0eebc99-9c0b-4ef8-bb6d-6bb9bd380a11", "hello"]

MIXED_COLS = "a bool, b bigint, c bool, d bigint, e bool, f bigint"
SORTED_COLS = "b bigint, d bigint, f bigint, a bool, c bool, e bool"
BULK = 500


LIVE = """SELECT pg_relation_size('mixed') / 8192 AS mixed_pages,
       pg_relation_size('sorted') / 8192 AS sorted_pages;
SELECT pg_column_size(ROW(1::int, 2::bigint)) AS int_bigint,
       pg_column_size(ROW(2::bigint, 1::int)) AS bigint_int;
"""


def mixed_row(i):
    return [i % 2 == 0, i, i % 3 == 0, i * 2, i % 5 == 0, i * 3]


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    psql("DROP TABLE IF EXISTS " + ", ".join(TABLES) + ";", echo=False)
    datadir = value("SHOW data_directory;")
    fixture = {"server": value("SELECT version();"), "tables": {}}

    def insert(table, rows):
        """Single-row INSERTs, each its own transaction; returns the psql
        transcript and records rows and xids for the fixture."""
        text = ""
        for row in rows:
            sql = (f"INSERT INTO {table} VALUES ("
                   + ", ".join(literal(v) for v in row) + ") RETURNING xmin;\n")
            t = psql(sql)
            xid = int(t.split("\n")[3].strip())       # the one row of RETURNING
            fixture["tables"][table]["inserts"].append(
                {"sql": sql.strip(), "xid": xid, "rows": [row]})
            text += t
        return text

    def create(table, cols):
        t = psql(f"CREATE TABLE {table} ({cols}){OPTS};\n")
        fixture["tables"][table] = {"columns": columns(table), "inserts": []}
        return t

    def snapshot(table):
        """Copy the pages before anything reads the table (a read can set
        hint bits)."""
        fixture["tables"][table]["pages"] = raw_pages(table)

    # 1. What pg_type says about each type's layout.
    names = ["bool", "int2", "int4", "int8", "float4", "float8", "oid", "date",
             "timestamp", "uuid", "text", "varchar", "bytea", "numeric"]
    sql = ("SELECT typname, typlen, typbyval, typalign, typstorage FROM pg_type\n"
           "WHERE typname IN (" + ", ".join(f"'{n}'" for n in names) + ")\n"
           "ORDER BY typlen DESC, typname;\n")
    out.save("01-pg-type.txt", psql(sql))
    fixture["pg_type"] = [dict(zip(("typname", "typlen", "typbyval", "typalign", "typstorage"),
                                   r.split("|"))) for r in value(sql).splitlines()]

    # 2. (int, bigint) against (bigint, int).
    text = create("ib", "a int, b bigint") + create("bi", "b bigint, a int")
    text += insert("ib", [[1, 2]]) + insert("bi", [[2, 1]])
    snapshot("ib")
    snapshot("bi")
    for t in ("ib", "bi"):
        text += psql(f"SELECT lp_off, lp_len, t_data FROM heap_page_items(get_raw_page('{t}', 0));\n")
    out.save("02-order.txt", text)

    # 3. The same six columns in two orders, 500 rows each.
    text = create("mixed", MIXED_COLS) + create("sorted", SORTED_COLS)
    for t, sel in (("mixed", "i % 2 = 0, i, i % 3 = 0, i * 2, i % 5 = 0, i * 3"),
                   ("sorted", "i, i * 2, i * 3, i % 2 = 0, i % 3 = 0, i % 5 = 0")):
        sql = f"INSERT INTO {t} SELECT {sel} FROM generate_series(1, {BULK}) AS i;"
        text += psql(sql + "\n")
        xid = int(value(f"SELECT t_xmin FROM heap_page_items(get_raw_page('{t}', 0)) WHERE lp = 1;"))
        rows = [mixed_row(i) for i in range(1, BULK + 1)]
        if t == "sorted":
            rows = [[r[1], r[3], r[5], r[0], r[2], r[4]] for r in rows]
        fixture["tables"][t]["inserts"].append({"sql": sql, "xid": xid, "rows": rows})
        snapshot(t)
    for t in ("mixed", "sorted"):
        text += psql(
            f"SELECT lp_len, lp_off FROM heap_page_items(get_raw_page('{t}', 0)) WHERE lp <= 2;\n"
            f"SELECT count(*) AS rows_on_page_0 FROM heap_page_items(get_raw_page('{t}', 0));\n"
            f"SELECT pg_relation_size('{t}') / 8192 AS pages;\n")
    out.save("03-rows-per-page.txt", text)

    # 4. NULLs: no bytes, a bitmap, and the alignment of what follows.
    text = create("nulls", MIXED_COLS)
    text += insert("nulls", [[True, 2, True, 4, True, 6], [True, None, True, 4, None, 6]])
    snapshot("nulls")
    text += psql("SELECT lp, lp_len, t_infomask, t_hoff, t_bits, t_data\n"
                 "FROM heap_page_items(get_raw_page('nulls', 0));\n")
    out.save("04-nulls.txt", text)

    # 5. Nine columns: the bitmap needs a second byte.
    text = create("nine", ", ".join(f"c{i} int" for i in range(1, 10)))
    text += insert("nine", [[None, 2, 3, 4, 5, 6, 7, 8, 9]])
    snapshot("nine")
    text += psql("SELECT lp_len, t_hoff, t_bits, t_data FROM heap_page_items(get_raw_page('nine', 0));\n")
    out.save("05-nine.txt", text)

    # 6. One row of every type.
    text = create("every", "b bool, s smallint, i int, l bigint, r real, d double precision,\n"
                           "                    dt date, ts timestamp, u uuid, t text")
    text += insert("every", [EVERY])
    snapshot("every")
    text += psql("SELECT lp_len, t_data FROM heap_page_items(get_raw_page('every', 0));\n"
                 "SELECT unnest(tuple_data_split('every'::regclass, t_data, t_infomask,\n"
                 "                               t_infomask2, t_bits)) AS column_bytes\n"
                 "FROM heap_page_items(get_raw_page('every', 0));\n")
    out.save("06-every.txt", text)

    # 7. text of 126 and 127 bytes: the 1-byte header's limit.
    text = create("notes", "flag bool, body text")
    text += insert("notes", [[True, "a" * 126], [True, "a" * 127]])
    snapshot("notes")
    text += psql("SELECT lp, lp_len, substr(t_data, 1, 8) AS first_8_bytes\n"
                 "FROM heap_page_items(get_raw_page('notes', 0));\n")
    out.save("07-varlena.txt", text)

    # 8. STORAGE PLAIN: never a 1-byte header.
    text = create("packed", "body text") + create("plain", "body text STORAGE PLAIN")
    text += insert("packed", [["hello"]]) + insert("plain", [["hello"]])
    snapshot("packed")
    snapshot("plain")
    for t in ("packed", "plain"):
        text += psql(f"SELECT lp_len, t_data FROM heap_page_items(get_raw_page('{t}', 0));\n")
    out.save("08-plain.txt", text)

    # 9. Reads come last: they can change the pages.
    out.save("09-column-size.txt", psql(
        "SELECT length(body), pg_column_size(body) FROM notes;\n"))

    # The lesson's live SQL box (its setup.sql makes mixed and sorted the
    # same way); recorded without the echo, as the box prints it.
    out.save("12-live.txt", psql(LIVE, echo=False, aligned=True))

    # 10. tinypg reads the server's file.
    psql("CHECKPOINT;", echo=False)
    path = value("SELECT pg_relation_filepath('every');")
    types = ",".join(c["type"] for c in fixture["tables"]["every"]["columns"])
    out.save("10-tinypg-inspect.txt", shell(
        f'python3 -m tinypg inspect "$PGDATA/{path}" --types {types}', REPO,
        {"PGDATA": datadir}))

    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
