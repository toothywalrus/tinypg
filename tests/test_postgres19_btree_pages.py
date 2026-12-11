"""Lesson 17: tinypg's B-tree against PostgreSQL 19.0's
(tools/record_btree_pages.py). CREATE INDEX rebuilt by tinypg must give
the server's pages byte for byte but for pd_lsn and pd_checksum; searches
on the recorded pages must find every row; and a search that reads the
root from before a leaf split must move right to find the keys that went
to the new page."""

import json
import os
import unittest

from tinypg.cli import replay_btree_pages

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_btree_pages.json")


class Postgres19BtreePagesTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.events = []

        def on_event(what, r, same):
            self.assertTrue(same, (what, r.get("blkno")))
            self.events.append((what, r))

        self.assertTrue(replay_btree_pages(self.fixture, on_event))

    def test_every_page_built(self):
        pages = [r for what, r in self.events if what == "page"]
        self.assertEqual([r["blkno"] for r in pages], [0, 1, 2, 3, 4])
        self.assertEqual(pages[0]["order"], [1, 2, 4, 3])

    def test_stale_root_moves_right(self):
        (_, r), = [e for e in self.events if e[0] == "stale"]
        self.assertEqual(r["found"], r["keys"])
        self.assertEqual((r["moved"][0], r["moved"][-1], len(r["moved"])), (1058, 1464, 204))


if __name__ == "__main__":
    unittest.main()
