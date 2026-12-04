"""Lesson 4: tinypg's free space map against one recorded from PostgreSQL
19.0 (tools/record_fsm.py)."""

import json
import os
import tempfile
import unittest

from tinypg.cli import replay_fsm

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_fsm.json")


class Postgres19FsmTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)

    def same(self, mine, theirs):
        self.assertEqual(len(mine), len(theirs))
        for a, b in zip(mine, theirs):
            self.assertEqual(a[8:], bytes.fromhex(b)[8:])     # pd_lsn needs a WAL

    def test_replay(self):
        fx = self.fixture

        def fsm_pages(table):
            return [table.fsm.peek(b).page.data for b in range(table.fsm.nblocks())]

        def step(event, table, info):
            if event == "row" and info["last"]:
                self.same([table.read_page(b).data for b in range(table.nblocks())],
                          fx["bulk"]["heap"])
                self.same(fsm_pages(table), fx["bulk"]["fsm"])
            elif event == "vacuum":
                self.same(fsm_pages(table), fx["vacuum"]["fsm"])
            elif event == "single":
                self.assertEqual(list(info["tid"]), info["ins"]["ctid"])
                self.same(fsm_pages(table), info["ins"]["fsm"])

        with tempfile.TemporaryDirectory() as d:
            table = replay_fsm(fx, d, step)
            self.same([table.read_page(b).data for b in range(table.nblocks())],
                      fx["final_heap"])


if __name__ == "__main__":
    unittest.main()
