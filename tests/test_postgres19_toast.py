"""Lesson 3: tinypg's TOAST against tables recorded from PostgreSQL 19.0
(tools/record_toast.py)."""

import json
import os
import tempfile
import unittest

from tinypg.cli import fixture_value, replay
from tinypg.heapfile import HeapFile
from tinypg.toast import TOAST_DESC, ToastRel

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_toast.json")


def pages(tf):
    return [bytes.fromhex(h) for h in tf["pages"]], [bytes.fromhex(h) for h in tf["toast"]["pages"]]


class Postgres19ToastTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)

    def test_pglz_tables_identical_except_lsn(self):
        """Table and TOAST relation, byte for byte: pglz's output, the
        compressed and external headers, the TOAST pointers, the chunks."""
        for name in ("docs", "pair"):
            tf = self.fixture["tables"][name]
            with self.subTest(table=name), tempfile.TemporaryDirectory() as d:
                table = replay(tf, os.path.join(d, "t"))
                theirs, ttheirs = pages(tf)
                for rel, want in ((table, theirs), (table.toast.heap, ttheirs)):
                    mine = [rel.read_page(b).data for b in range(rel.nblocks())]
                    self.assertEqual(len(mine), len(want))
                    for a, b in zip(mine, want):
                        self.assertEqual(a[8:], b[8:])   # pd_lsn needs a WAL

    def test_reads_lz4_values(self):
        """tinypg does not compress with LZ4, but reads what the server wrote."""
        tf = self.fixture["tables"]["docs_lz4"]
        with tempfile.TemporaryDirectory() as d:
            theirs, ttheirs = pages(tf)
            for path, data in (("t", theirs), ("toast", ttheirs)):
                with open(os.path.join(d, path), "wb") as f:
                    f.write(b"".join(data))
            toast = ToastRel(HeapFile(os.path.join(d, "toast"), TOAST_DESC), None, None)
            table = HeapFile(os.path.join(d, "t"), tf["columns"], toast)
            got = [values for _, _, values in table.scan()]
        want = [[fixture_value(v) for v in row] for ins in tf["inserts"] for row in ins["rows"]]
        self.assertEqual(got, want)

    def test_lz4_tables_refused_on_write(self):
        tf = self.fixture["tables"]["docs_lz4"]
        with tempfile.TemporaryDirectory() as d, self.assertRaises(NotImplementedError):
            replay(tf, os.path.join(d, "t"))


if __name__ == "__main__":
    unittest.main()
