"""tinypg against pages recorded from PostgreSQL 19.0 (tools/record_pg19.py)."""

import json
import os
import tempfile
import unittest

from tinypg.cli import replay
from tinypg.page import Page

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_fruit.json")


class Postgres19Test(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)

    def test_lower_and_upper_after_each_insert(self):
        seen = []

        def record(table, tid, row, ins):
            if ins["pd_lower"] is not None:
                h = table.read_page(tid[0]).header()
                seen.append((h.lower, h.upper))

        with tempfile.TemporaryDirectory() as d:
            replay(self.fixture, os.path.join(d, "t"), record)
        expected = [(i["pd_lower"], i["pd_upper"]) for i in self.fixture["inserts"]
                    if i["pd_lower"] is not None]
        self.assertEqual(seen, expected)

    def test_pages_identical_except_lsn_and_checksum(self):
        with tempfile.TemporaryDirectory() as d:
            table = replay(self.fixture, os.path.join(d, "t"))
            mine = [table.read_page(b).data for b in range(table.nblocks())]
        theirs = [bytes.fromhex(h) for h in self.fixture["pages"]]
        self.assertEqual(len(mine), len(theirs))
        for a, b in zip(mine, theirs):
            # pd_lsn (bytes 0-7) comes from WAL, pd_checksum (8-9) is
            # computed on write; tinypg has neither yet.
            self.assertEqual(a[10:], b[10:])
            self.assertEqual(Page(a).header().checksum, 0)


if __name__ == "__main__":
    unittest.main()
