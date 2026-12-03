import os
import tempfile
import unittest

from tinypg.heapfile import HeapFile
from tinypg.page import BLCKSZ


class HeapFileTest(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.TemporaryDirectory()
        self.path = os.path.join(self.dir.name, "fruit")
        self.table = HeapFile(self.path, ["int", "text"])

    def tearDown(self):
        self.dir.cleanup()

    def test_file_grows_one_page_at_a_time(self):
        self.assertEqual(os.path.getsize(self.path), 0)
        self.table.insert([1, "apple"], xid=10)
        self.assertEqual(os.path.getsize(self.path), BLCKSZ)

    def test_insert_returns_ctid_and_stores_it(self):
        self.assertEqual(self.table.insert([1, "apple"], xid=10), (0, 1))
        self.assertEqual(self.table.insert([2, "fig"], xid=11), (0, 2))
        self.assertEqual(self.table.fetch((0, 2)), [2, "fig"])
        rows = list(self.table.scan())
        self.assertEqual([(tid, h["ctid"], h["xmin"]) for tid, h, _ in rows],
                         [((0, 1), (0, 1), 10), ((0, 2), (0, 2), 11)])

    def test_prune_xid_is_the_oldest_inserter(self):
        self.table.insert([1, "a"], xid=11)
        self.table.insert([2, "b"], xid=10)
        self.table.insert([3, "c"], xid=12)
        self.assertEqual(self.table.read_page(0).header().prune_xid, 10)

    def test_second_page(self):
        tids = [self.table.insert([i, f"row {i:03}"], xid=10) for i in range(300)]
        per_page = (BLCKSZ - 24) // (4 + 40)          # 40-byte tuples
        self.assertEqual(tids[per_page - 1], (0, per_page))
        self.assertEqual(tids[per_page], (1, 1))
        self.assertEqual(os.path.getsize(self.path), 2 * BLCKSZ)
        self.assertEqual(self.table.fetch((1, 1)), [per_page, f"row {per_page:03}"])

    def test_tiny_tuples_stop_at_291(self):
        table = HeapFile(os.path.join(self.dir.name, "t"), ["int"])
        tids = [table.insert([None], xid=10) for _ in range(292)]
        self.assertEqual(tids[290], (0, 291))
        self.assertEqual(tids[291], (1, 1))


if __name__ == "__main__":
    unittest.main()
