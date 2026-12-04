"""Lesson 9: the commit log and xid assignment, on cases the recordings
don't reach: the special xids, wraparound of the counter, sub-committed
subtransactions on another page, and parents getting xids before their
children."""

import struct
import unittest

from tinypg.clog import (ABORTED, COMMITTED, FIRST_NORMAL_XID, IN_PROGRESS, SUB_COMMITTED,
                         Clog, Transaction, XidGen, parse_xact, place, segment_name)


class ClogTest(unittest.TestCase):
    def test_place(self):
        self.assertEqual(place(664), (0, 166, 0))
        self.assertEqual(place(667), (0, 166, 6))
        self.assertEqual(place(32767), (0, 8191, 6))
        self.assertEqual(place(32768), (1, 0, 0))
        self.assertEqual(segment_name(0), "0000")
        self.assertEqual(segment_name(31), "001F")

    def test_zeropage_at_the_first_xid_of_a_page(self):
        logged = []
        clog = Clog()
        gen = XidGen(32767, clog, lambda *r: logged.append(r))
        clog.zero_page(0)
        self.assertEqual(gen.get_new_xid(), 32767)
        self.assertEqual(logged, [])
        self.assertEqual(gen.get_new_xid(), 32768)
        self.assertEqual(logged, [(3, 0x00, 0, struct.pack("<q", 1))])
        self.assertIn(1, clog.pages)

    def test_wraparound_skips_the_special_xids(self):
        clog = Clog()
        clog.zero_page(0xFFFFFFFF // 32768)
        gen = XidGen(0xFFFFFFFF, clog)
        self.assertEqual(gen.get_new_xid(), 0xFFFFFFFF)
        self.assertEqual(gen.next_full, 1 << 32 | FIRST_NORMAL_XID)
        self.assertEqual(gen.get_new_xid(), FIRST_NORMAL_XID)    # zeroes page 0 again
        self.assertIn(0, clog.pages)

    def test_parent_gets_its_xid_first(self):
        clog = Clog()
        clog.zero_page(0)
        t = Transaction(XidGen(100, clog))
        t.savepoint("s")
        t.savepoint("u")
        self.assertEqual(t.write(), 102)                # top 100, s 101, u 102
        self.assertEqual(t.current_xid_if_assigned(), 100)

    def test_commit_across_pages_passes_through_sub_committed(self):
        seen = []
        clog = Clog(on_set=lambda x, old, new: seen.append((x, old, new)))
        clog.zero_page(0)
        clog.zero_page(1)
        clog.set_tree_status(32767, [32768], COMMITTED)
        self.assertEqual(seen, [(32768, IN_PROGRESS, SUB_COMMITTED),
                                (32767, IN_PROGRESS, COMMITTED),
                                (32768, SUB_COMMITTED, COMMITTED)])

    def test_abort_record_lists_committed_children(self):
        out = []
        clog = Clog()
        clog.zero_page(0)
        t = Transaction(XidGen(10, clog), lambda *r: out.append(r))
        t.write()
        t.savepoint("s")
        t.write()
        t.release("s")
        t.rollback()
        (rmid, info, xid, main), = out
        self.assertEqual((rmid, xid), (1, 10))
        self.assertEqual(parse_xact(info, main), (ABORTED, [11]))
        self.assertEqual((clog.get(10), clog.get(11)), (ABORTED, ABORTED))

    def test_no_xid_no_record(self):
        out = []
        clog = Clog()
        clog.zero_page(0)
        t = Transaction(XidGen(10, clog), lambda *r: out.append(r))
        t.commit()
        self.assertEqual(out, [])


if __name__ == "__main__":
    unittest.main()
