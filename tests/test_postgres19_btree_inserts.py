"""Lesson 18: tinypg's inserts against PostgreSQL 19.0's
(tools/record_btree_inserts.py). Starting from the empty index, tinypg
makes the session's inserts with the rows' heap TIDs; after each
statement every page must be the server's but for pd_lsn and
pd_checksum, and the B-tree WAL records the server wrote must be the
inserts, splits and new roots tinypg made, in the same order."""

import json
import os
import unittest

from tinypg.btree import is_leaf, opaque
from tinypg.cli import replay_btree_inserts

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_btree_inserts.json")


class Postgres19BtreeInsertsTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)
        cls.steps = []
        cls.leaf_free = {}
        index = {}

        def on_step(step, r, same):
            cls.steps.append((step["label"], r, same))
            ix = index["ix"]
            cls.leaf_free[step["label"]] = {
                b: ix.pages[b].free_space() for b in range(1, ix.nblocks)
                if is_leaf(opaque(ix.pages[b]))}

        def on_event(kind, d, ix):
            index["ix"] = ix

        cls.ok = replay_btree_inserts(cls.fixture, on_step, on_event)

    def test_every_step_the_same(self):
        self.assertTrue(self.ok)
        self.assertEqual([label for label, _, same in self.steps if same],
                         ["one", "fill", "first-split", "ascending", "middle"])

    def test_first_split_is_rightmost_and_makes_a_root(self):
        (r,) = [r for label, r, _ in self.steps if label == "first-split"]
        self.assertEqual(r["not_insert_leaf"], ["SPLIT_R 0 367 408 0 @1,2", "NEWROOT 1 @3,1,0"])

    def test_ascending_splits_the_root_again(self):
        (r,) = [r for label, r, _ in self.steps if label == "ascending"]
        others = r["not_insert_leaf"]
        self.assertEqual(sum(e.startswith("SPLIT_R 0 ") for e in others), 407)
        self.assertEqual({e.split("@")[0] for e in others if e.startswith("SPLIT_R 0 ")},
                         {"SPLIT_R 0 367 408 0 "})
        self.assertEqual(sum(e.startswith("INSERT_UPPER") for e in others), 406)
        self.assertEqual(others[-2:], ["SPLIT_R 1 286 409 0 @3,411,409", "NEWROOT 2 @412,3,0"])
        self.assertEqual((r["meta"].root, r["meta"].level), (412, 2))

    def test_ascending_leaves_but_the_last_have_808_free(self):
        free = self.leaf_free["ascending"]
        self.assertEqual({b for b, f in free.items() if f != 808}, {410})
        self.assertEqual(free[410], 7308)

    def test_middle_split_is_fifty_fifty(self):
        (r,) = [r for label, r, _ in self.steps if label == "middle"]
        self.assertEqual(r["not_insert_leaf"],
                         ["SPLIT_L 0 204 83 0 @206,413,207", "INSERT_UPPER 207 @3,206"])


if __name__ == "__main__":
    unittest.main()
