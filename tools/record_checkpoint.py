"""Record lesson 7's evidence ("Checkpoints, full-page writes and checksums")
from a PostgreSQL 19 server.

    PGHOST=... PGPORT=... PGUSER=postgres PGDATABASE=course_internals \\
        python3 tools/record_checkpoint.py --out DIR

Needs psql, a superuser (it reads data and WAL files with
pg_read_binary_file() and runs CHECKPOINT), pageinspect and pg_walinspect
(created if missing), and a server with data checksums on,
full_page_writes on and wal_compression off; it checks all three. It
drops and recreates the tables ledger (60 rows of about 1000 bytes, nine
pages) and hints (10 small rows), then:

1. runs CHECKPOINT, so that every page is in its file with a checksum, and
   reads the pages' checksums through pageinspect and the files' bytes;
2. in one transaction inserts a row into ledger's last page, the first
   change to it since the checkpoint, and then a second, short row;
3. in a new session counts the rows of hints, which no one has read since
   they were inserted, so the scan sets hint bits on its page;
4. runs CHECKPOINT again, and reads the two changed pages from the files.
It reads the WAL each step wrote through pg_walinspect and from the
segment files.

Other processes may log in between (the background writer's running
transactions, autovacuum) and a timed checkpoint may start; the script
checks that its records came out as planned and that no checkpoint other
than its own ran, and tries again, at most five times.

Writes:
  DIR/NN-*.txt                         psql output, verbatim; tinypg's
                                       checksums (03) and comparison (08)
  tests/fixtures/pg19_checkpoint.json  pages before and after, the WAL
                                       bytes of each step, LSNs, xids
"""

import argparse
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from pgrec import REPO, Out, Session, psql, shell, tables, value  # noqa: E402

FIXTURE = os.path.join(REPO, "tests", "fixtures", "pg19_checkpoint.json")
ROWS = 60                      # 7 rows a page: blocks 0 to 7 full, block 8 has 4
LEDGER_ROW = "repeat(chr(65 + i % 26), 1000)"
NEW_ROWS = [[61, "Q" * 1000], [62, "short"]]


def lsn(text):
    hi, lo = text.split("/")
    return int(hi, 16) << 32 | int(lo, 16)


def wal_bytes(start, end, tli, seg_size):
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


def file_pages(rel):
    data = bytes.fromhex(value(f"SELECT encode(pg_read_binary_file("
                               f"pg_relation_filepath('{rel}')), 'hex');"))
    return [data[i:i + 8192].hex() for i in range(0, len(data), 8192)]


RECORDS = ("SELECT start_lsn, prev_lsn, xid, resource_manager AS rmgr, record_type,\n"
           "       record_length AS length, fpi_length AS fpi, block_ref\n"
           "FROM pg_get_wal_records_info('{a}', '{b}');")


def records(a, b):
    rows = []
    for line in value("SELECT start_lsn, end_lsn, prev_lsn, xid, resource_manager, record_type,"
                      f" fpi_length, block_ref FROM pg_get_wal_records_info('{a}', '{b}');"
                      ).splitlines():
        s, e, p, x, rm, rt, fpi, bref = line.split("|")
        rows.append({"start": lsn(s), "end": lsn(e), "prev": lsn(p), "xid": int(x),
                     "rmgr": rm, "type": rt, "fpi": int(fpi), "block_ref": bref})
    return rows


def step(name, sql):
    """One psql session: the insert position before, sql (shown), and after."""
    s = Session()
    s.step("before", "SELECT pg_current_wal_insert_lsn();", shown=False)
    s.step(name, sql)
    s.step("after", "SELECT pg_current_wal_insert_lsn();", shown=False)
    got = s.run()
    a, b = got["before"].strip(), got["after"].strip()
    # pg_walinspect reads only WAL that is on disk, and a read-only
    # statement's records may not be yet. A non-transactional logical
    # message with flush => true logs one small record and flushes the log
    # past it, without an xid. (Not a commit of a transaction that wrote
    # nothing else: that commits asynchronously, which stops hint bits from
    # being set for nearby xids until the WAL writer flushes.)
    psql("SELECT pg_logical_emit_message(false, 'tinypg', 'flush', true);", echo=False)
    return got[name], a, b, records(a, b)


def attempt(out, tli, seg):
    redo = lambda: value("SELECT redo_lsn FROM pg_control_checkpoint();")  # noqa: E731
    for t in ("ledger", "hints"):
        psql(f"DROP TABLE IF EXISTS {t};", echo=False)
    setup = psql("CREATE TABLE ledger (id int, note text) WITH (autovacuum_enabled = off);\n"
                 f"INSERT INTO ledger SELECT i, {LEDGER_ROW} FROM generate_series(1, {ROWS}) AS i;\n"
                 "CREATE TABLE hints (id int) WITH (autovacuum_enabled = off);\n"
                 "INSERT INTO hints SELECT generate_series(1, 10);\n"
                 "CHECKPOINT;\n"
                 "SELECT pg_relation_filepath('ledger') AS ledger, pg_relation_filepath('hints')"
                 " AS hints;\n"
                 "SELECT redo_lsn, checkpoint_lsn FROM pg_control_checkpoint();\n")
    redo1 = redo()
    nblocks = int(value("SELECT pg_relation_size('ledger') / 8192;"))
    last = nblocks - 1
    sums = psql("SELECT blkno, (page_header(get_raw_page('ledger', blkno))).checksum AS pd_checksum,\n"
                "       page_checksum(get_raw_page('ledger', blkno), blkno) AS computed\n"
                f"FROM generate_series(0, {last}) AS blkno;\n")
    before = {"ledger": file_pages("ledger"), "hints": file_pages("hints")}

    text_fpw, a, b, fpw = step("fpw", "SELECT redo_lsn FROM pg_control_checkpoint();\nBEGIN;\n"
                               f"INSERT INTO ledger VALUES ({NEW_ROWS[0][0]}, repeat('Q', 1000));\n"
                               f"INSERT INTO ledger VALUES ({NEW_ROWS[1][0]}, '{NEW_ROWS[1][1]}');\n"
                               "COMMIT;")
    if [r["type"] for r in fpw] != ["INSERT", "INSERT", "COMMIT"] or len({r["xid"] for r in fpw}) != 1:
        return "the transaction's WAL has other records: " + ", ".join(r["type"] for r in fpw)
    if not (fpw[0]["fpi"] > 0 and fpw[1]["fpi"] == 0):
        return f"full-page images not as planned: {[r['fpi'] for r in fpw]}"
    shown_fpw = psql(RECORDS.format(a=a, b=b))

    text_hint, a2, b2, hint = step("hint", "SELECT count(*) FROM hints;")
    hfile = value("SELECT pg_relation_filenode('hints');")
    ours = [r for r in hint if f"/{hfile} " in r["block_ref"]]
    if len(ours) != 1 or ours[0]["type"] != "FPI_FOR_HINT":
        return "the scan of hints logged " + ", ".join(f"{r['type']} {r['block_ref']}" for r in hint)
    shown_hint = psql(RECORDS.format(a=a2, b=b2))
    if redo() != redo1:
        return "a checkpoint began before the script's own"

    stat = "SELECT num_requested, buffers_written FROM pg_stat_checkpointer;\n"
    text_ck, a3, b3, ck = step("checkpoint", stat + "CHECKPOINT;\n" + stat +
                               "SELECT redo_lsn, checkpoint_lsn, redo_wal_file\n"
                               "FROM pg_control_checkpoint();")
    types = [r["type"] for r in ck]
    if "CHECKPOINT_REDO" not in types or types[-1] != "CHECKPOINT_ONLINE":
        return "the checkpoint's WAL: " + ", ".join(types)
    ctl = tables(text_ck)[2][0]
    redo_rec = ck[types.index("CHECKPOINT_REDO")]
    if lsn(ctl["redo_lsn"]) != redo_rec["start"] or lsn(ctl["checkpoint_lsn"]) != ck[-1]["start"]:
        return "pg_control does not point at the script's checkpoint"
    ck = ck[types.index("CHECKPOINT_REDO"):]
    shown_ck = psql(RECORDS.format(a=a3, b=b3))
    after_pages = psql(
        "SELECT 'ledger' AS rel, {b} AS blkno, lsn, checksum AS pd_checksum,\n"
        "       page_checksum(p, {b}) AS computed\n"
        "FROM pg_read_binary_file(pg_relation_filepath('ledger'), {b} * 8192, 8192) AS p,\n"
        "     page_header(p)\n"
        "UNION ALL\n"
        "SELECT 'hints', 0, lsn, checksum, page_checksum(p, 0)\n"
        "FROM pg_read_binary_file(pg_relation_filepath('hints'), 0, 8192) AS p,\n"
        "     page_header(p);\n".format(b=last))
    after = {"ledger": file_pages("ledger")[last], "hints": file_pages("hints")[0]}

    db = int(value("SELECT oid FROM pg_database WHERE datname = current_database();"))
    h = ours[0]
    fixture = {
        "server": value("SELECT version();"), "tli": tli, "seg_size": seg,
        "sysid": int(value("SELECT system_identifier FROM pg_control_system();")),
        "locators": {t: [1663, db, int(value(f"SELECT pg_relation_filenode('{t}');"))]
                     for t in ("ledger", "hints")},
        "columns": {"ledger": ["int4", "text"], "hints": ["int4"]},
        "redo": lsn(redo1), "before": before, "after": after, "last": last,
        "fpw": {"rows": NEW_ROWS, "xid": fpw[0]["xid"], "start": fpw[0]["start"],
                "prev": fpw[0]["prev"], "end": fpw[-1]["end"], "records": fpw,
                "wal": wal_bytes(fpw[0]["start"], fpw[-1]["end"], tli, seg).hex()},
        "hint": {"start": h["start"], "prev": h["prev"], "end": h["end"], "record": h,
                 "wal": wal_bytes(h["start"], h["end"], tli, seg).hex()},
        "checkpoint": {"start": ck[0]["start"], "prev": ck[0]["prev"], "end": ck[-1]["end"],
                       "records": ck, "control": ctl,
                       "wal": wal_bytes(ck[0]["start"], ck[-1]["end"], tli, seg).hex()},
    }
    out.save("01-setup.txt", setup)
    out.save("02-checksums.txt", sums)
    out.save("04-fpw.txt", text_fpw + shown_fpw)
    out.save("05-hint.txt", text_hint + shown_hint)
    out.save("06-checkpoint.txt", text_ck + shown_ck)
    out.save("07-after.txt", after_pages)
    with open(FIXTURE, "w") as f:
        json.dump(fixture, f, indent=1)
        f.write("\n")
    out.save("03-tinypg-checksums.txt", shell(
        "python3 -m tinypg checksums tests/fixtures/pg19_checkpoint.json", REPO))
    out.save("08-tinypg-compare.txt", shell(
        "python3 -m tinypg compare tests/fixtures/pg19_checkpoint.json", REPO))
    return None


def main():
    os.environ["PGTZ"] = "UTC"
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, help="directory for the outputs")
    out = Out(ap.parse_args().out)
    for name, want in {"data_checksums": "on", "full_page_writes": "on",
                       "wal_compression": "off"}.items():
        if value(f"SHOW {name};") != want:
            sys.exit(f"{name} must be {want} for this recording")
    for ext in ("pg_walinspect", "pageinspect"):
        psql(f"CREATE EXTENSION IF NOT EXISTS {ext};", echo=False)
    tli = int(value("SELECT timeline_id FROM pg_control_checkpoint();"))
    seg = int(value("SELECT setting FROM pg_settings WHERE name = 'wal_segment_size';"))
    for n in range(5):
        why = attempt(out, tli, seg)
        if why is None:
            print(f"recorded {len(os.listdir(out.path))} outputs in {out.path}; fixture {FIXTURE}")
            return
        print(f"attempt {n + 1}: {why}; trying again", file=sys.stderr)
    sys.exit("gave up after five attempts")


if __name__ == "__main__":
    main()
