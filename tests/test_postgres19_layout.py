"""Lesson 2: tinypg's tuples against tables recorded from PostgreSQL 19.0
(tools/record_tuple_layout.py)."""

import json
import os
import tempfile
import unittest

from tinypg.cli import replay
from tinypg.types import TYPES

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_layout.json")


class Postgres19LayoutTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)

    def test_type_table_matches_pg_type(self):
        for row in self.fixture["pg_type"]:
            t = TYPES.get(row["typname"])
            if t is None:                      # numeric: listed, not implemented
                continue
            self.assertEqual((t.len, t.byval, t.align, t.storage),
                             (int(row["typlen"]), row["typbyval"] == "t",
                              row["typalign"], row["typstorage"]), row["typname"])

    def test_every_table_identical_except_lsn(self):
        for name, tf in self.fixture["tables"].items():
            with self.subTest(table=name), tempfile.TemporaryDirectory() as d:
                table = replay(tf, os.path.join(d, "t"))
                mine = [table.read_page(b).data for b in range(table.nblocks())]
                theirs = [bytes.fromhex(h) for h in tf["pages"]]
                self.assertEqual(len(mine), len(theirs))
                for a, b in zip(mine, theirs):
                    self.assertEqual(a[8:], b[8:])   # pd_lsn needs a WAL


if __name__ == "__main__":
    unittest.main()
