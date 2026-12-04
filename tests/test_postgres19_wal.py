"""Lesson 6: tinypg's WAL against PostgreSQL 19.0's (tools/record_wal.py):
the same rows with the same xid, continuing the server's log where the
transaction began, give the same records byte for byte, the same page
headers between them, the same pd_lsn, and the log flushed before the page
is written."""

import contextlib
import io
import json
import os
import unittest

from tinypg.cli import compare_wal_fixture, server_records

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_wal.json")


class Postgres19WalTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)

    def test_reads_the_servers_records(self):
        recs = server_records(self.fixture)
        self.assertEqual([(r.start, r.prev) for r in recs],
                         [(r["start"], r["prev"]) for r in self.fixture["records"]])
        self.assertTrue(all(r.crc_ok for r in recs))
        self.assertTrue(any(r.pages_crossed for r in recs))

    def test_same_bytes(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bad = compare_wal_fixture(self.fixture)
        self.assertEqual(bad, 0, out.getvalue())
