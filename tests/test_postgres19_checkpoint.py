"""Lesson 7: tinypg against PostgreSQL 19.0 (tools/record_checkpoint.py):
pg_checksum_page() on every recorded data file page, the full-page image
of the first change after a checkpoint, FPI_FOR_HINT from a scan, the
checkpoint's records, and the pages the checkpoint wrote, byte for byte."""

import contextlib
import io
import json
import os
import unittest

from tinypg.checksum import pg_checksum_page
from tinypg.cli import compare_checkpoint_fixture

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_checkpoint.json")


class Postgres19CheckpointTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)

    def test_checksums(self):
        pages = [(bytes.fromhex(h), b) for hs in self.fixture["before"].values()
                 for b, h in enumerate(hs)]
        pages += [(bytes.fromhex(self.fixture["after"]["ledger"]), self.fixture["last"]),
                  (bytes.fromhex(self.fixture["after"]["hints"]), 0)]
        for page, b in pages:
            self.assertEqual(int.from_bytes(page[8:10], "little"), pg_checksum_page(page, b))

    def test_same_bytes(self):
        with contextlib.redirect_stdout(io.StringIO()) as out:
            bad = compare_checkpoint_fixture(self.fixture)
        self.assertEqual(bad, 0, out.getvalue())
