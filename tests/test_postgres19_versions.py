"""Lesson 10: tinypg's UPDATE and DELETE against PostgreSQL 19.0's
(tools/record_versions.py). Each recorded statement, applied by tinypg to
the page as the server had it just before, must give the server's page
just after, but for pd_lsn and pd_checksum (tinypg writes no WAL here and
the checksum is computed when a page is written). Following t_ctid on the
last page must end where the server's currtid2() did."""

import json
import os
import unittest

from tinypg.cli import (VERSION_STEPS, apply_version_step, masked, version_visible)
from tinypg.heaptuple import make_desc
from tinypg.page import Page
from tinypg.versions import latest_tid

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_versions.json")


class Postgres19VersionsTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.desc = make_desc(self.fixture["columns"])

    def test_each_statement_writes_the_servers_page(self):
        got = []
        for step, spec in zip(self.fixture["steps"], VERSION_STEPS):
            page = Page(bytearray.fromhex(step["before"]))
            got.append(apply_version_step(page, self.desc, step, spec))
            self.assertEqual(masked(page.data), masked(bytes.fromhex(step["after"])),
                             step["sql"])
        self.assertEqual(got, [(1, 4, True, False), (4, 5, True, False), (2, 6, False, True),
                               (3, None, False, True), (5, 7, True, False)])

    def test_latest_versions_match_currtid2(self):
        page = Page(bytearray.fromhex(self.fixture["final"]))
        status = {int(k): v for k, v in self.fixture["status"].items()}
        for tid, want in self.fixture["latest"].items():
            b, o = (int(x) for x in tid.strip("()").split(","))
            got, _ = latest_tid(page, b, o, version_visible(status))
            self.assertEqual(list(got), want, tid)


if __name__ == "__main__":
    unittest.main()
