"""Lesson 16: tinypg's freezing against PostgreSQL 19.0's
(tools/record_freezing.py). Each VACUUM's page, report lines, freeze
plans and hint-bit full page image must match; after pg_resetwal's xid
jump, the wrap limit, the visible rows and age() must too."""

import json
import os
import unittest

from tinypg.cli import replay_freeze

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_freezing.json")


class Postgres19FreezingTest(unittest.TestCase):
    def setUp(self):
        with open(FIXTURE) as f:
            self.fixture = json.load(f)
        self.steps = []

        def on_event(ev, r, same):
            self.assertTrue(same, ev and ev["sql"])
            self.steps.append((ev, r))

        self.assertTrue(replay_freeze(self.fixture, on_event))

    def test_opportunistic_freezing(self):
        (_, a), (_, b) = self.steps[:2]
        self.assertTrue(a["freeze"].did_tuple_hint_fpi and a["freeze"].do_freeze)
        self.assertFalse(b["freeze"].did_tuple_hint_fpi or b["freeze"].do_freeze)
        self.assertFalse(a["freeze"].pagefrz.freeze_required)

    def test_freeze_option(self):
        ev, r = self.steps[2]
        self.assertTrue(r["aggressive"] and r["freeze"].pagefrz.freeze_required)
        self.assertEqual(len(r["freeze"].plans), 3)

    def test_multixact_removed(self):
        ev, r = self.steps[3]
        self.assertEqual(ev["table"], "m")
        self.assertEqual([p.xmax for p in r["freeze"].plans], [0])

    def test_jump(self):
        _, r = self.steps[4]
        self.assertEqual(r["visible"], [1])
        self.assertEqual(r["limits"].wrap, 2**32 - 1)
        self.assertEqual(r["age"], -2146435748)


if __name__ == "__main__":
    unittest.main()
