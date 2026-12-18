"""Lesson 21: tinypg reading a GIN and a GiST index that PostgreSQL 19.0
wrote (tools/record_gin_gist.py). The entries must be the tables' rows, and
the searches must return what the server returned."""

import contextlib
import io
import os
import types
import unittest

from tinypg.cli import cmd_gin, cmd_gist
from tinypg.gin import decode_posting, encode_posting
from tinypg.gist import Box

FIXTURE = os.path.join(os.path.dirname(__file__), "fixtures", "pg19_gin_gist.json")


class Postgres19GinGistTest(unittest.TestCase):
    def run_command(self, command):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            status = command(types.SimpleNamespace(fixture=FIXTURE))
        self.assertEqual(status, 0, out.getvalue())
        self.assertNotIn("DIFFERENT", out.getvalue())
        return out.getvalue()

    def test_gin(self):
        self.assertIn("key 1: 3000 rows, posting tree", self.run_command(cmd_gin))

    def test_gist(self):
        self.assertIn("index blocks read 0 3 4 7 2", self.run_command(cmd_gist))


class PostingListTest(unittest.TestCase):
    def test_round_trip_at_every_length_of_a_delta(self):
        for delta in (1, 127, 128, 2 ** 14 - 1, 2 ** 14, 2 ** 21, 2 ** 35):
            start = 1 << 11 | 1
            tids = [(v >> 11, v & 2047) for v in (start, start + delta)]
            data = encode_posting(tids)
            self.assertEqual(len(data) % 2, 0)
            self.assertEqual(decode_posting(data), (tids, len(data)))

    def test_one_tid_takes_eight_bytes(self):
        self.assertEqual(len(encode_posting([(5, 3)])), 8)

    def test_distance_to_a_box(self):
        b = Box(10, 10, 0, 0)
        self.assertEqual(b.distance(5, 5), 0)
        self.assertEqual(b.distance(13, 14), 5)


if __name__ == "__main__":
    unittest.main()
