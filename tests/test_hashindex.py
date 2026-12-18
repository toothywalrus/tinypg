"""Lesson 20: the arithmetic of a hash index, and searches on one tinypg
grew further than the recording."""

import unittest

from tinypg.hashindex import (HashIndex, doinsert, hash_int4, hash_to_bucket, search,
                              spare_index, total_buckets)


class HashIndexTest(unittest.TestCase):
    def test_hash_int4(self):
        # SELECT hashint4(k) on PostgreSQL 19.0, as unsigned numbers
        self.assertEqual(hash_int4(1), -1905060026 % 2 ** 32)
        self.assertEqual(hash_int4(2600), -617026767 % 2 ** 32)

    def test_a_missing_bucket_is_part_of_the_one_it_splits_from(self):
        # three buckets: hashes ending in 11 have no bucket 3 yet
        self.assertEqual([hash_to_bucket(h, 2, 3, 1) for h in range(4)], [0, 1, 2, 1])

    def test_one_split_moves_entries_only_between_two_buckets(self):
        for n in range(2, 70):
            def bucket(h, n):
                high = (1 << (n - 1).bit_length()) - 1
                return hash_to_bucket(h, n - 1, high, high >> 1)
            for h in range(300):
                if bucket(h, n) != bucket(h, n + 1):
                    self.assertEqual(bucket(h, n + 1), n)

    def test_splitpoint_phases(self):
        # README: group 10 adds 512 buckets in four phases of 128
        self.assertEqual([total_buckets(p) for p in (0, 1, 2, 9, 10, 11, 12, 13, 14)],
                         [1, 2, 4, 512, 640, 768, 896, 1024, 1280])
        for n in range(1, 5000):
            p = spare_index(n)
            self.assertLessEqual(n, total_buckets(p))
            self.assertTrue(p == 0 or n > total_buckets(p - 1))

    def test_overflow_bits_and_blocks_are_inverses(self):
        ix = HashIndex()
        for i in range(6000):
            doinsert(ix, i % 7, (i // 200, i % 200 + 1))
        m = ix.meta()
        for bit in range(m.spares[m.ovflpoint]):
            self.assertEqual(m.overflow_bit(m.overflow_block(bit)), bit)
        self.assertEqual(m.ntuples, 6000)
        for k in range(7):
            self.assertEqual(len(search(ix, k)[0]), len(range(k, 6000, 7)))


if __name__ == "__main__":
    unittest.main()
