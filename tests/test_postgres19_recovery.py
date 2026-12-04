"""Lesson 8: tinypg's crash recovery against PostgreSQL 19.0's
(tools/record_recovery.py). For each recorded crash, recovery over the
files and log the crash left behind must write the same pages as the
server's own recovery did; the copy of crash 2 with a torn page must fail
as the server's did."""

import contextlib
import io
import json
import os
import tempfile
import unittest

from tinypg.bufmgr import InvalidPage
from tinypg.cli import replay_recovery
from tinypg.recovery import DONE, NEEDS_REDO, RESTORED, read_control

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_recovery.json")


class Postgres19RecoveryTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)

    def run_crash(self, key, torn=False):
        with tempfile.TemporaryDirectory() as d:
            r = replay_recovery(self.fixture, key, d, torn)
            with open(os.path.join(d, "rel"), "rb") as f:
                return r, f.read()

    def test_control_files(self):
        for key in ("crash1", "crash2"):
            c = read_control(bytes.fromhex(self.fixture[key]["control"]))
            self.assertTrue(c.crc_ok)
            self.assertEqual(c.state_name, "in production")
            self.assertEqual(c.checkpoint_copy.redo, self.fixture[key]["redo"])

    def test_crash1_image_then_redo(self):
        r, pages = self.run_crash("crash1")
        self.assertEqual([s.blocks[0][1] for s in r.steps if s.blocks],
                         [RESTORED, NEEDS_REDO, NEEDS_REDO, NEEDS_REDO])
        self.assertEqual(pages, bytes.fromhex(self.fixture["crash1"]["after"]))
        self.assertNotIn(self.fixture["crash1"]["xids"]["A"], r.committed)

    def test_crash2_skips_what_the_page_has(self):
        r, pages = self.run_crash("crash2")
        self.assertEqual([s.blocks[0][1] for s in r.steps if s.blocks],
                         [DONE, DONE, NEEDS_REDO])
        self.assertEqual(pages, bytes.fromhex(self.fixture["crash2"]["after"]))

    def test_crash2_torn_copy_fails(self):
        with self.assertRaisesRegex(InvalidPage, "invalid page in block 1"):
            self.run_crash("crash2", torn=True)


if __name__ == "__main__":
    unittest.main()
