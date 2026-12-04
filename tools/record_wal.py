"""Record lesson 6's evidence ("The write-ahead log") from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \\
        python3 tools/record_wal.py --out DIR

Needs psql, a superuser (pg_read_binary_file() reads the WAL segment files),
and the extensions pg_walinspect, pageinspect and pg_buffercache, which it
creates if missing. Default settings are fine: wal_level replica or
logical is not needed, only that wal_compression is off (images would be
compressed) and that full_page_writes is on; the script checks both.

It drops and recreates the table notes, then:

1. in one transaction inserts 4 rows of about 2000 bytes, which fill block
   0 (a fifth would start block 1, and the free space map's first page,
   whose update logs a full-page image when checksums are on), and commits;
2. reads the WAL from where the insert position was before the
   transaction to where it is after: the records through pg_walinspect,
   the bytes straight from the segment file, and both heap pages;
3. in a second transaction inserts a short row, which still fits in block
   0, reads that page's LSN
   and the WAL flush position, evicts the page's buffer with
   pg_buffercache_evict(), which has to write it, and reads the flush
   position and the page's LSN in the file again before committing.

Another process may write WAL in between (the background writer logs the
running transactions every 15 seconds, the checkpointer may start a
checkpoint), which would put foreign records among the transaction's or
flush the log early. The script checks for both, and that no checkpoint
began during the run, and tries again, at most five times.

Writes:
  DIR/NN-*.txt                    psql output, verbatim; tinypg's reading of
                                  the WAL bytes (04) and its comparison (06)
  tests/fixtures/pg19_wal.json    rows, xids, LSNs, the WAL bytes, the pages
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Out, Session, psql, shell, tables, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_wal.json")
ROWS = 4
LEN = 1990                              # a 2022-byte tuple, under TOAST's 2032
ROW = f"repeat(chr(96 + i), {LEN})"     # 'a' * 1990, 'b' * 1990, ...
SHORT = [ROWS + 1, "e" * 10]            # the second transaction's row


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def wal_bytes(start, end, tli, seg_size):
    """The log from start to end, read from the segment files."""
    out, pos = b"", start
    per_id = 0x100000000 // seg_size
    while pos < end:
        segno, off = divmod(pos, seg_size)
        n = min(seg_size - off, end - pos)
        name = f"{tli:08X}{segno // per_id:08X}{segno % per_id:08X}"
        out += bytes.fromhex(value(f"SELECT encode(pg_read_binary_file('pg_wal/{name}',"
                                   f" {off}, {n}), 'hex');"))
        pos += n
    return out


RECORDS = ("SELECT start_lsn, end_lsn, prev_lsn, xid, resource_manager AS rmgr, record_type,\n"
           "       record_length AS length, main_data_length AS main, fpi_length AS fpi,\n"
           "       description\n"
           "FROM pg_get_wal_records_info('{a}', '{b}');")
RECORD_DATA = ("SELECT start_lsn, end_lsn, prev_lsn, xid, resource_manager, record_type,"
               " fpi_length, block_ref FROM pg_get_wal_records_info('{a}', '{b}');")


def records(a, b):
    rows = []
    for line in value(RECORD_DATA.format(a=a, b=b)).splitlines():
        s, e, p, x, rm, rt, fpi, bref = line.split("|")
        rows.append({"start": lsn(s), "end": lsn(e), "prev": lsn(p), "xid": int(x),
                     "rmgr": rm, "type": rt, "fpi": int(fpi), "block_ref": bref})
    return rows


def attempt(out):
    redo0 = value("SELECT redo_lsn FROM pg_control_checkpoint();")
    psql("DROP TABLE IF EXISTS notes;", echo=False)
    setup = psql("CREATE TABLE notes (id int, body text) WITH (autovacuum_enabled = off);\n"
                 "SELECT pg_relation_filepath('notes');\n"
                 "SHOW wal_segment_size;\n"
                 "SELECT timeline_id FROM pg_control_checkpoint();\n")

    # 1. the transaction, in one session
    s = Session()
    s.step("before", "SELECT pg_current_wal_insert_lsn();", shown=False)
    s.step("insert", "BEGIN;\n"
                     f"INSERT INTO notes SELECT i, {ROW}\nFROM generate_series(1, {ROWS}) AS i;\n"
                     "SELECT pg_current_xact_id() AS xid, pg_current_wal_insert_lsn() AS insert_lsn,\n"
                     "       pg_current_wal_flush_lsn() AS flush_lsn;\n"
                     "COMMIT;\n"
                     "SELECT pg_current_wal_insert_lsn() AS insert_lsn,"
                     " pg_current_wal_flush_lsn() AS flush_lsn;")
    s.step("after", "SELECT pg_current_wal_insert_lsn();", shown=False)
    got = s.run()
    before, after = got["before"].strip(), got["after"].strip()
    recs = records(before, after)
    xid = recs[0]["xid"] if recs else 0
    if (len(recs) != ROWS + 1 or any(r["xid"] != xid for r in recs)
            or [r["type"] for r in recs] != ["INSERT+INIT"] + ["INSERT"] * (ROWS - 1) + ["COMMIT"]
            or any(r["fpi"] for r in recs)):
        return f"the WAL from {before} to {after} is not just the transaction: " + \
            ", ".join(f"{r['rmgr']}/{r['type']} xid {r['xid']}" for r in recs)
    shown_records = psql(RECORDS.format(a=before, b=after), echo=True)
    nblocks = int(value("SELECT pg_relation_size('notes') / 8192;"))
    assert nblocks == 1, nblocks
    pages = [value(f"SELECT encode(get_raw_page('notes', {b}), 'hex');") for b in range(nblocks)]

    # 3. the flush experiment, in another session
    s = Session()
    s.step("before", "SELECT pg_current_wal_insert_lsn();", shown=False)
    s.step("flush", "BEGIN;\n"
                    f"INSERT INTO notes VALUES ({SHORT[0]}, '{SHORT[1]}');\n"
                    "SELECT lsn AS page_lsn, pg_current_wal_flush_lsn() AS flush_lsn\n"
                    "FROM page_header(get_raw_page('notes', 0));\n"
                    "SELECT b.bufferid, e.* FROM pg_buffercache b, pg_buffercache_evict(b.bufferid) e\n"
                    "WHERE b.relfilenode = pg_relation_filenode('notes') AND b.relblocknumber = 0;\n"
                    "SELECT pg_current_wal_flush_lsn() AS flush_lsn;\n"
                    "SELECT lsn AS page_lsn_in_file\n"
                    "FROM page_header(pg_read_binary_file(pg_relation_filepath('notes'), 0, 8192));\n"
                    "COMMIT;")
    s.step("after", "SELECT pg_current_wal_insert_lsn();", shown=False)
    got2 = s.run()
    text = got2["flush"]
    t = tables(text)
    page_lsn, flush0 = t[0][0]["page_lsn"], t[0][0]["flush_lsn"]
    buf, evicted, flushed = (t[1][0][k] for k in ("bufferid", "buffer_evicted", "buffer_flushed"))
    flush1, disk = t[2][0]["flush_lsn"], t[3][0]["page_lsn_in_file"]
    if not lsn(page_lsn) > lsn(flush0):
        return f"the log was already flushed past the page's LSN ({flush0} >= {page_lsn})"
    assert evicted == "t" and flushed == "t", text
    assert lsn(flush1) >= lsn(page_lsn) and disk == page_lsn, text
    recs2 = records(got2["before"].strip(), got2["after"].strip())
    ins = [r for r in recs2 if r["rmgr"] == "Heap"]
    assert len(ins) == 1 and ins[0]["end"] == lsn(page_lsn) and not ins[0]["fpi"], recs2

    redo1 = value("SELECT redo_lsn FROM pg_control_checkpoint();")
    if redo1 != redo0:
        return f"a checkpoint began during the run (redo {redo0} -> {redo1})"

    tli = int(value("SELECT timeline_id FROM pg_control_checkpoint();"))
    seg = int(value("SELECT setting FROM pg_settings WHERE name = 'wal_segment_size';"))
    first, last = recs[0], recs[-1]
    fixture = {
        "server": value("SELECT version();"),
        "table": "notes", "columns": ["int4", "text"],
        "rows": [[i, chr(96 + i) * LEN] for i in range(1, ROWS + 1)],
        "locator": [1663, int(value("SELECT oid FROM pg_database WHERE datname = current_database();")),
                    int(value("SELECT pg_relation_filenode('notes');"))],
        "tli": tli, "seg_size": seg,
        "sysid": int(value("SELECT system_identifier FROM pg_control_system();")),
        "xid": xid, "prev": first["prev"], "start": first["start"], "end": last["end"],
        "flush_during": lsn(tables(got["insert"])[0][0]["flush_lsn"]),
        "records": recs,
        "wal": wal_bytes(first["start"], last["end"], tli, seg).hex(),
        "pages": pages,
        "flush": {"row": SHORT, "xid": ins[0]["xid"], "start": ins[0]["start"],
                  "end": ins[0]["end"], "prev": ins[0]["prev"],
                  "wal": wal_bytes(ins[0]["start"], ins[0]["end"], tli, seg).hex(),
                  "page_lsn": lsn(page_lsn), "flush_before": lsn(flush0),
                  "flush_after": lsn(flush1), "file_lsn": lsn(disk),
                  "evicted_buffer": int(buf), "block": 0},
    }
    out.save("01-setup.txt", setup)
    out.save("02-insert.txt", got["insert"])
    out.save("03-records.txt", shown_records)
    out.save("05-flush.txt", text)
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    out.save("04-tinypg-read.txt", shell(
        "python3 -m tinypg waldump tests/fixtures/pg19_wal.json", REPO))
    out.save("06-tinypg-compare.txt", shell(
        "python3 -m tinypg compare tests/fixtures/pg19_wal.json", REPO))
    return None


def main():
    os.environ["PGTZ"] = "UTC"          # the commit time, as pg_walinspect prints it
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    for name, want in {"wal_compression": "off", "full_page_writes": "on"}.items():
        if value(f"SHOW {name};") != want:
            sys.exit(f"{name} must be {want} for this recording")
    for ext in ("pg_walinspect", "pageinspect", "pg_buffercache"):
        psql(f"CREATE EXTENSION IF NOT EXISTS {ext};", echo=False)
    for n in range(5):
        why = attempt(out)
        if why is None:
            print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")
            return
        print(f"attempt {n + 1}: {why}; trying again", file=sys.stderr)
    sys.exit("gave up after five attempts")


if __name__ == "__main__":
    main()
