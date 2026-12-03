"""Record lesson 3's evidence ("TOAST") from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \
        python3 tools/record_toast.py --out DIR

Needs psql, a superuser, pageinspect in the database, and read access to
the data directory. Drops and recreates the tables docs, pair and docs_lz4.

Writes:
  DIR/NN-*.txt                     psql and shell output, verbatim, ending
                                   with tinypg's comparison against the
                                   fixture just recorded
  tests/fixtures/pg19_toast.json   each table's columns, its INSERTs, their
                                   xids and the value OIDs the server chose,
                                   and the raw pages of the table and of its
                                   TOAST relation
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from pgrec import REPO, Out, columns, psql, raw_pages, shell, value  # noqa: E402
from tinypg.heaptuple import deform_datums, read_header  # noqa: E402
from tinypg.page import BLCKSZ, Page  # noqa: E402
from tinypg.cli import WORDS  # noqa: E402
from tinypg.toast import TOAST_DESC  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_toast.json")
OPTS = " WITH (autovacuum_enabled = off, toast.autovacuum_enabled = off)"


def sql_of(v):
    """A value as SQL. Long values are recipes that tinypg's fixture loader
    rebuilds the same way (cli.fixture_value)."""
    if isinstance(v, int):
        return str(v)
    if isinstance(v, str):
        return "'" + v + "'"
    kind, args = next(iter(v.items()))
    if kind == "repeat":
        return f"repeat('{args[0]}', {args[1]})"
    if kind == "sha256_base64":
        return ("(SELECT string_agg(encode(sha256(i::text::bytea), 'base64'), '' ORDER BY i)"
                f" FROM generate_series({args[0]}, {args[1]}) AS i)")
    if kind == "words":
        arr = "ARRAY[" + ", ".join(f"'{w}'" for w in WORDS) + "]"
        return (f"(SELECT string_agg(({arr})[1 + (i * i * 31 + i * 7) % {len(WORDS)}], ' '"
                f" ORDER BY i) FROM generate_series(1, {args}) AS i)")
    raise ValueError(v)


DOCS = [
    [1, "a short note"],
    [2, {"repeat": ["pglz compresses repeats. ", 200]}],
    [3, {"sha256_base64": [1, 91]}],
    [4, {"words": 2000}],
    [5, {"repeat": ["naïve café ", 300]}],
    [6, {"repeat": ["x", 2000]}],
    [7, {"repeat": ["x", 2001]}],
    [8, {"repeat": ["abc", 100000]}],
]
PAIR = [[{"sha256_base64": [1, 35]}, {"sha256_base64": [36, 70]}]]
LZ4 = [[2, {"repeat": ["pglz compresses repeats. ", 200]}],
       [3, {"sha256_base64": [1, 91]}],
       [8, {"repeat": ["abc", 100000]}]]

LIVE = "SELECT id, length(body), pg_column_size(body), pg_column_compression(body)\nFROM docs ORDER BY id;\n"


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    psql("DROP TABLE IF EXISTS docs, pair, docs_lz4;", echo=False)
    datadir = value("SHOW data_directory;")
    fixture = {"server": value("SELECT version();"), "tables": {}}

    def create(table, cols):
        t = psql(f"CREATE TABLE {table} ({cols}){OPTS};\n")
        relid = int(value(f"SELECT reltoastrelid FROM pg_class WHERE relname = '{table}';"))
        fixture["tables"][table] = {"columns": columns(table), "inserts": [],
                                    "default_toast_compression":
                                        value("SHOW default_toast_compression;"),
                                    "toast": {"relid": relid,
                                              "name": value(f"SELECT {relid}::regclass;")}}
        return t

    def insert(table, rows):
        text = ""
        for row in rows:
            sql = (f"INSERT INTO {table} VALUES (" + ", ".join(sql_of(v) for v in row)
                   + ") RETURNING xmin;\n")
            t = psql(sql)
            xid = int(t.split("\n")[3].strip())
            fixture["tables"][table]["inserts"].append({"sql": sql.strip(), "xid": xid,
                                                        "rows": [row]})
            text += t
        return text

    def snapshot(table):
        """Copy the table's and its TOAST relation's pages before anything
        reads them, and note which value OIDs each INSERT was given, in the
        order the server stored them (chunk 0 of each value, physical order)."""
        tf = fixture["tables"][table]
        tf["pages"] = raw_pages(table)
        tf["toast"]["pages"] = raw_pages(tf["toast"]["name"])
        firsts = []
        for h in tf["toast"]["pages"]:
            page = Page(bytes.fromhex(h))
            for off in range(1, page.max_offset() + 1):
                tup = page.get_item(off)
                chunk_id, seq, _ = deform_datums(tup, TOAST_DESC)
                if int.from_bytes(seq, "little") == 0:
                    firsts.append((read_header(tup)["xmin"], int.from_bytes(chunk_id, "little")))
        for ins in tf["inserts"]:
            ins["toast_oids"] = [oid for xid, oid in firsts if xid == ins["xid"]]

    def toast_items(table):
        name = fixture["tables"][table]["toast"]["name"]
        return psql(
            f"SELECT b AS blk, lp, lp_len, t_xmin, substr(t_data, 1, 12) AS id_seq_header\n"
            f"FROM generate_series(0, pg_relation_size('{name}') / {BLCKSZ} - 1) AS b,\n"
            f"     heap_page_items(get_raw_page('{name}', b));\n")

    # 1. A table with a text column gets a TOAST relation.
    text = create("docs", "id int, body text COMPRESSION pglz")
    toast = fixture["tables"]["docs"]["toast"]["name"]
    text += psql(f"SELECT reltoastrelid::regclass FROM pg_class WHERE relname = 'docs';\n"
                 f"SELECT attname, typname, attstorage FROM pg_attribute\n"
                 f"JOIN pg_type ON pg_type.oid = atttypid\n"
                 f"WHERE attrelid = '{toast}'::regclass AND attnum > 0 ORDER BY attnum;\n"
                 f"SELECT indexrelid::regclass, indkey FROM pg_index\n"
                 f"WHERE indrelid = '{toast}'::regclass;\n")
    out.save("01-create.txt", text)

    # 2. Eight values, from a short note to 300 KB.
    out.save("02-inserts.txt", insert("docs", DOCS))
    snapshot("docs")
    out.save("03-items.txt", psql(
        "SELECT lp, lp_len, t_infomask, substr(t_data, 1, 26) AS first_26_bytes\n"
        "FROM heap_page_items(get_raw_page('docs', 0));\n"
        "SELECT t_data FROM heap_page_items(get_raw_page('docs', 0)) WHERE lp = 7;\n"))
    out.save("04-toast-items.txt", toast_items("docs"))

    # 3. Two medium values in one row: only one has to move.
    text = create("pair", "a text COMPRESSION pglz, b text COMPRESSION pglz")
    text += insert("pair", PAIR)
    snapshot("pair")
    text += psql("SELECT lp_len, t_infomask, substr(t_data, 1, 26) AS first_26_bytes\n"
                 "FROM heap_page_items(get_raw_page('pair', 0));\n")
    text += toast_items("pair")
    out.save("05-pair.txt", text)

    # 4. The server's default compression, lz4.
    text = psql("SHOW default_toast_compression;\n")
    text += create("docs_lz4", "id int, body text")
    text += insert("docs_lz4", LZ4)
    snapshot("docs_lz4")
    text += psql("SELECT lp, lp_len, substr(t_data, 1, 26) AS first_26_bytes\n"
                 "FROM heap_page_items(get_raw_page('docs_lz4', 0));\n")
    out.save("06-lz4.txt", text)

    # 5. Reads come last: they can change the pages.
    out.save("07-sizes.txt", psql(
        LIVE + "SELECT id, length(body), pg_column_size(body), pg_column_compression(body)\n"
        "FROM docs_lz4 ORDER BY id;\n"
        f"SELECT pg_relation_size('docs') AS docs, pg_relation_size('{toast}') AS toast;\n"))
    out.save("10-live.txt", psql(LIVE, echo=False, aligned=True))

    # 6. tinypg reads the server's files, the TOAST relation included.
    psql("CHECKPOINT;", echo=False)
    path = value("SELECT pg_relation_filepath('docs');")
    tpath = value(f"SELECT pg_relation_filepath('{toast}');")
    out.save("08-tinypg-inspect.txt", shell(
        f'python3 -m tinypg inspect "$PGDATA/{path}" --types int,text'
        f' --toast "$PGDATA/{tpath}"', REPO, {"PGDATA": datadir}))

    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    # 7. tinypg replays the INSERTs and compares its pages with the server's.
    out.save("11-tinypg-compare.txt", shell(
        "python3 -m tinypg compare tests/fixtures/pg19_toast.json", REPO))
    print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")


if __name__ == "__main__":
    main()
