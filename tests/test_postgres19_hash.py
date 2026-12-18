"""Lesson 20: tinypg's hash index against PostgreSQL 19.0's
(tools/record_hash_indexes.py). tinypg makes the empty index and every
recorded insert; after each step every page must be the server's but for
pd_lsn and pd_checksum, and the index's WAL records the same."""

import json
import os
import unittest

from tinypg.cli import replay_hash
from tinypg.hashindex import search

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_hash.json")


class Postgres19HashTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)
        cls.steps = {}

        def on_step(step, r, same):
            m = r["index"].meta()
            chains = [r["index"].chain(b) for b in range(m.maxbucket + 1)]
            cls.steps[step["label"]] = (r, same, [[r["index"].pages[b].max_offset() for b in c]
                                                  for c in chains])

        cls.ok = replay_hash(cls.fixture, on_step)

    def test_every_step_the_same(self):
        self.assertTrue(self.ok)
        self.assertEqual(len(self.steps), 6)

    def test_first_split(self):
        r, _, counts = self.steps["615"]
        self.assertEqual(counts, [[153], [313], [149]])
        self.assertEqual([k for k, _ in r["events"]],
                         ["INSERT", "SPLIT_ALLOCATE_PAGE", "SPLIT_PAGE", "SPLIT_COMPLETE",
                          "DELETE", "SPLIT_CLEANUP"])

    def test_overflow_page_added_then_freed(self):
        self.assertEqual(self.steps["to 921"][2], [[219], [407, 63], [232]])
        r, _, counts = self.steps["922"]
        self.assertEqual(counts, [[219], [223], [233], [247]])
        self.assertEqual(r["events"][-1][0], "SQUEEZE_PAGE")

    def test_one_key_stays_in_one_bucket(self):
        r, _, counts = self.steps["one key"]
        self.assertEqual(counts, [[0], [0], [0], [407] * 4 + [372], [0], [0], [0]])
        tids, read = search(r["index"], 7)
        self.assertEqual((len(tids), read), (2000, [6, 8, 9, 4, 7]))


if __name__ == "__main__":
    unittest.main()
