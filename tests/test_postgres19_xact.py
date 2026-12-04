"""Lesson 9: tinypg's commit log against PostgreSQL 19.0's
(tools/record_xact.py). The recorded pg_xact files must read as the
statuses pg_xact_status() reported; replaying the recorded commit, abort
and ZEROPAGE records over the file from one checkpoint must give the file
at the part's last recorded checkpoint, byte for byte; and the recorded sessions, run through tinypg's
Transaction from the checkpoint's next xid, must get the same xids, write
the same records (but for commit times) and the same file."""

import json
import os
import unittest

from tinypg.checkpoint import CheckPoint
from tinypg.cli import xact_fixture_get
from tinypg.clog import (ABORTED, COMMITTED, IN_PROGRESS, Clog, Transaction, XidGen,
                         replay)
from tinypg.wal import RM_XACT_ID, RM_XLOG_ID, next_start, read_next_record

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_xact.json")
RM_CLOG_ID = 3


def records(fixture, part):
    """The recorded part's records from its redo point to its last checkpoint."""
    get, seg = xact_fixture_get(part), fixture["seg_size"]
    rec, out = read_next_record(get, part["redo"], None, seg), []
    while rec.start < part["end"]:
        out.append(rec)
        rec = read_next_record(get, next_start(rec.end, seg), rec.start, seg)
    return out


def next_xid(fixture, part):
    """The next xid in the first checkpoint record after the redo point."""
    ck = next(r for r in records(fixture, part) if r.rmid == RM_XLOG_ID and r.info == 0x10)
    return CheckPoint.unpack(ck.main).next_xid


class Postgres19XactTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.p1, self.p2 = self.fixture["part1"], self.fixture["part2"]

    def clog(self, part, key):
        return Clog.from_segments({0: bytes.fromhex(part[key])})

    def test_files_read_as_pg_xact_status_said(self):
        x = self.p1["xids"]
        mid, after = self.clog(self.p1, "mid"), self.clog(self.p1, "after")
        want = {"commit": COMMITTED, "rollback": ABORTED, "open": IN_PROGRESS,
                "top": COMMITTED, "a": COMMITTED, "b": ABORTED}
        self.assertEqual({k: mid.get(v) for k, v in x.items()}, want)
        want["open"] = ABORTED            # terminated
        self.assertEqual({k: after.get(v) for k, v in x.items()}, want)
        a2 = self.clog(self.p2, "after")
        self.assertEqual([a2.get(v) for v in self.p2["xids"]],
                         [COMMITTED, ABORTED, COMMITTED, ABORTED])

    def test_replay_gives_the_last_checkpoints_file(self):
        for part in (self.p1, self.p2):
            clog = self.clog(part, "before")
            replay(clog, xact_fixture_get(part), part["redo"], part["end"],
                   self.fixture["seg_size"])
            self.assertEqual(clog.segment(0), bytes.fromhex(part["after"]))
        self.assertEqual(len(clog.segment(0)), 16384)

    def logged(self, part):
        return [(r.rmid, r.info, r.xid, r.main[8:] if r.rmid == RM_XACT_ID else r.main)
                for r in records(self.fixture, part) if r.rmid in (RM_XACT_ID, RM_CLOG_ID)]

    def simulate(self, part):
        out = []
        clog = self.clog(part, "before")

        def log(rmid, info, xid, main):
            out.append((rmid, info, xid, main[8:] if rmid == RM_XACT_ID else main))
        gen = XidGen(next_xid(self.fixture, part), clog, log)
        return gen, clog, out, log

    def test_part1_sessions(self):
        gen, clog, out, log = self.simulate(self.p1)
        t = Transaction(gen, log)                     # reads, then inserts
        self.assertIsNone(t.current_xid_if_assigned())
        got = [t.write()]
        self.assertEqual(t.current_xid_if_assigned(), got[0])
        t.commit()
        t = Transaction(gen, log)                     # inserts, rolls back
        got.append(t.write())
        t.rollback()
        a = Transaction(gen, log)                     # session A
        got.append(a.write())
        t = Transaction(gen, log)                     # savepoints
        got.append(t.write())
        t.savepoint("a")
        got.append(t.write())
        t.savepoint("b")
        got.append(t.write())
        t.rollback_to("b")
        t.release("a")
        t.commit()
        self.assertEqual(clog.segment(0), bytes.fromhex(self.p1["mid"]))
        a.rollback()                                  # terminated
        self.assertEqual(got, list(self.p1["xids"].values()))
        self.assertEqual(out, self.logged(self.p1))
        self.assertEqual(clog.segment(0), bytes.fromhex(self.p1["after"]))

    def test_part2_next_page(self):
        gen, clog, out, log = self.simulate(self.p2)
        got = []
        for i in range(4):
            t = Transaction(gen, log)
            got.append(t.write())
            t.commit() if i % 2 == 0 else t.rollback()
        self.assertEqual(got, self.p2["xids"])
        self.assertEqual(out, self.logged(self.p2))       # ZEROPAGE before 32768's commit
        self.assertEqual(clog.segment(0), bytes.fromhex(self.p2["after"]))


if __name__ == "__main__":
    unittest.main()
