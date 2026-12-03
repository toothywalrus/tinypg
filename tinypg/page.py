"""A slotted page laid out the way PostgreSQL 19 lays out its pages.

Mirrors src/include/storage/bufpage.h and src/backend/storage/page/bufpage.c:
a 24-byte header, an array of 4-byte line pointers growing up from the
header, items growing down from the end, and free space in between.
"""

import struct
from typing import NamedTuple

BLCKSZ = 8192                # bytes in a page (PostgreSQL's default block size)
MAXIMUM_ALIGNOF = 8          # "Maximum data alignment" in pg_controldata
PG_PAGE_LAYOUT_VERSION = 4   # unchanged since PostgreSQL 8.3


def maxalign(n):
    """Round n up to a multiple of MAXIMUM_ALIGNOF (MAXALIGN in c.h)."""
    return (n + MAXIMUM_ALIGNOF - 1) & ~(MAXIMUM_ALIGNOF - 1)


# PageHeaderData. pd_lsn is one uint64 in PostgreSQL 19, but stored as two
# native-endian uint32 halves, high half first (PageXLogRecPtrSet).
#   pd_lsn_hi pd_lsn_lo pd_checksum pd_flags pd_lower pd_upper pd_special
#   pd_pagesize_version pd_prune_xid
PAGE_HEADER = struct.Struct("<IIHHHHHHI")
SIZE_OF_PAGE_HEADER = PAGE_HEADER.size          # 24

# ItemIdData: one uint32 with three bit fields, lowest bits first.
#   lp_off:15  lp_flags:2  lp_len:15
ITEM_ID = struct.Struct("<I")
SIZE_OF_ITEM_ID = ITEM_ID.size                  # 4

LP_UNUSED, LP_NORMAL, LP_REDIRECT, LP_DEAD = 0, 1, 2, 3


class PageHeader(NamedTuple):
    lsn: int
    checksum: int
    flags: int
    lower: int
    upper: int
    special: int
    pagesize_version: int
    prune_xid: int


class ItemId(NamedTuple):
    off: int
    flags: int
    len: int


def pack_item_id(off, flags, length):
    return off | flags << 15 | length << 17


def unpack_item_id(word):
    return ItemId(word & 0x7FFF, (word >> 15) & 0x3, word >> 17)


class PageFull(Exception):
    pass


class Page:
    """One BLCKSZ-byte page. self.data is exactly what goes to disk."""

    def __init__(self, data=None):
        if data is None:
            self.data = bytearray(BLCKSZ)
            self.init()
        else:
            assert len(data) == BLCKSZ
            self.data = bytearray(data)

    def init(self, special_size=0):
        """PageInit(): zero the page, then point lower and upper at the ends."""
        special_size = maxalign(special_size)
        self.data[:] = bytes(BLCKSZ)
        self.set_header(lower=SIZE_OF_PAGE_HEADER,
                        upper=BLCKSZ - special_size,
                        special=BLCKSZ - special_size,
                        pagesize_version=BLCKSZ | PG_PAGE_LAYOUT_VERSION)

    def header(self):
        lsn_hi, lsn_lo, *rest = PAGE_HEADER.unpack_from(self.data, 0)
        return PageHeader(lsn_hi << 32 | lsn_lo, *rest)

    def set_header(self, **changes):
        h = self.header()._replace(**changes)
        PAGE_HEADER.pack_into(self.data, 0, h.lsn >> 32, h.lsn & 0xFFFFFFFF,
                              *h[1:])

    def max_offset(self):
        """PageGetMaxOffsetNumber(): how many line pointers there are."""
        return (self.header().lower - SIZE_OF_PAGE_HEADER) // SIZE_OF_ITEM_ID

    def item_id(self, offnum):
        """Line pointer number offnum. Offset numbers start at 1, not 0."""
        if not 1 <= offnum <= self.max_offset():
            raise IndexError(f"no line pointer {offnum}")
        pos = SIZE_OF_PAGE_HEADER + (offnum - 1) * SIZE_OF_ITEM_ID
        return unpack_item_id(ITEM_ID.unpack_from(self.data, pos)[0])

    def get_item(self, offnum):
        """The bytes line pointer offnum points at: PageGetItem()."""
        lp = self.item_id(offnum)
        return bytes(self.data[lp.off:lp.off + lp.len])

    def free_space(self):
        """PageGetFreeSpace(): room left for one more item and its pointer."""
        h = self.header()
        return max(0, h.upper - h.lower - SIZE_OF_ITEM_ID)

    def add_item(self, item, max_items=None):
        """PageAddItem() for the case tinypg needs so far: append.

        The new line pointer goes at pd_lower, the item just below pd_upper.
        Returns the item's offset number. tinypg never deletes, so there are
        no unused line pointers to recycle yet.
        """
        h = self.header()
        offnum = self.max_offset() + 1
        if max_items is not None and offnum > max_items:
            raise PageFull(f"page already has {max_items} items")
        lower = h.lower + SIZE_OF_ITEM_ID
        upper = h.upper - maxalign(len(item))
        if lower > upper:
            raise PageFull(f"{len(item)}-byte item does not fit")
        ITEM_ID.pack_into(self.data, h.lower,
                          pack_item_id(upper, LP_NORMAL, len(item)))
        self.data[upper:upper + len(item)] = item
        self.set_header(lower=lower, upper=upper)
        return offnum
