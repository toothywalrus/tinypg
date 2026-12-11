"""Lesson 19: tinypg's deduplication and bottom-up deletion against
PostgreSQL 19.0's (tools/record_btree_dedup.py). Each index starts from
the server's pages; tinypg makes the sessions' index inserts with the
rows' keys and heap TIDs, told only which row versions earlier UPDATEs
replaced. After each step every page must be the server's but for pd_lsn
and pd_checksum, and the index's WAL records the same: DEDUP with its
number of posting lists, INSERT_POST, and DELETE with the offsets it
deleted."""

import json
import os
import unittest

from tinypg.btree import is_posting, items, n_posting
from tinypg.cli import replay_btree_dedup
from tinypg.page import Page

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_btree_dedup.json")


class Postgres19BtreeDedupTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        with open(FIXTURE) as f:
            cls.fixture = json.load(f)
        cls.steps = {}

        def on_step(step, r, same):
            r["page1"] = Page(bytes(r["index"].pages[1].data))
            cls.steps[step["label"]] = (r, same)

        cls.ok = replay_btree_dedup(cls.fixture, on_step)

    def test_every_step_the_same(self):
        self.assertTrue(self.ok)
        self.assertEqual([label for label in self.steps],
                         ["fill", "dedup", "posting-split", "single-value", "versions",
                          "bottom-up", "churn"])

    def test_dedup_makes_four_posting_lists(self):
        r, _ = self.steps["dedup"]
        self.assertEqual(r["not_insert_leaf"], ["DEDUP 4 @1"])
        page = r["page1"]
        self.assertEqual([n_posting(t) if is_posting(t) else 1 for t in items(page)],
                         [101, 1, 102, 102, 102])

    def test_posting_list_split(self):
        r, _ = self.steps["posting-split"]
        self.assertEqual(r["not_insert_leaf"], ["INSERT_POST 4 @1"])

    def test_single_value_dedups_nine_times_without_splitting(self):
        r, _ = self.steps["single-value"]
        self.assertEqual([x.split()[1] for x in r["not_insert_leaf"][1:]],
                         ["2", "3", "1", "2", "2", "1", "1", "1", "1"])
        self.assertFalse(any(x.startswith("SPLIT") for x in r["not_insert_leaf"]))

    def test_first_bottom_up_pass_visits_one_heap_block(self):
        r, _ = self.steps["bottom-up"]
        kind, d = next(e for e in r["events"] if e[0] == "delete")
        self.assertEqual(d["deleted"], [o + 5 * k for k in range(10) for o in (3, 4, 5)])
        self.assertEqual([b for b, *_ in d["explain"]["visits"]], [4])
        self.assertEqual(d["explain"]["visits"][0][2], 600)

    def test_churn_deletes_and_never_splits(self):
        r, _ = self.steps["churn"]
        kinds = [x.split()[0] for x in r["not_insert_leaf"]]
        self.assertEqual(kinds, ["DELETE"] * 53)
        self.assertEqual(r["records"], 2053)


if __name__ == "__main__":
    unittest.main()
