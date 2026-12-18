"""Reading PostgreSQL 19's GiST indexes, for points (lesson 21).

GiST is a balanced tree like a B-tree, but its keys have no order. An item
on an internal page holds a predicate that is true for everything under it:
for points, the smallest box around them. A search follows every item whose
box the question touches, which can be more than one per page (README in
src/backend/access/gist).

Here: the pages, the search for points in a box, the k nearest points by
the best-first search of gistgettuple(), and the choice of a subtree for a
new point by least enlargement (gistchoose(), box_penalty()). Not here:
changing an index, splitting a page, other types, NULLs.
"""

import heapq
import math
import struct
from typing import NamedTuple

from .btree import ITUP_HEADER, SIZE_OF_ITUP
from .page import BLCKSZ

F_LEAF = 1
OPAQUE = struct.Struct("<IIIHH")         # nsn (two halves), rightlink, flags, page id
GIST_PAGE_ID = 0xFF81
GIST_ROOT_BLKNO = 0
BOX = struct.Struct("<dddd")             # BOX: high.x, high.y, low.x, low.y


class Box(NamedTuple):
    x2: float
    y2: float
    x1: float
    y1: float

    def overlaps(self, other):
        return (self.x1 <= other.x2 and other.x1 <= self.x2
                and self.y1 <= other.y2 and other.y1 <= self.y2)

    def union(self, other):
        return Box(max(self.x2, other.x2), max(self.y2, other.y2),
                   min(self.x1, other.x1), min(self.y1, other.y1))

    def area(self):
        return (self.x2 - self.x1) * (self.y2 - self.y1)

    def distance(self, x, y):
        """From a point to the nearest point of the box; 0 inside."""
        return math.hypot(max(self.x1 - x, 0, x - self.x2), max(self.y1 - y, 0, y - self.y2))


class Item(NamedTuple):
    box: Box                             # a point is stored as a box of size 0
    block: int                           # a child page, or on a leaf the row's TID
    offset: int


def is_leaf(page):
    *_, flags, page_id = OPAQUE.unpack_from(page.data, BLCKSZ - OPAQUE.size)
    assert page_id == GIST_PAGE_ID
    return bool(flags & F_LEAF)


def items(page):
    out = []
    for n in range(1, page.max_offset() + 1):
        t = page.get_item(n)
        hi, lo, off, _ = ITUP_HEADER.unpack_from(t, 0)
        out.append(Item(Box(*BOX.unpack_from(t, SIZE_OF_ITUP)), hi << 16 | lo, off))
    return out


def search(read, query):
    """at <@ query: the TIDs of the points in the box, and the index
    blocks read, in order."""
    found, reads, todo = [], [], [GIST_ROOT_BLKNO]
    while todo:
        blkno = todo.pop(0)
        page = read(blkno)
        reads.append(blkno)
        hits = [it for it in items(page) if it.box.overlaps(query)]
        if is_leaf(page):
            found += [(it.block, it.offset) for it in hits]
        else:
            todo = [it.block for it in hits] + todo
    return found, reads


def nearest(read, x, y, k):
    """ORDER BY at <-> (x, y) LIMIT k: take the closest thing known so far,
    a page or a row, again and again. A page's distance is its box's, and
    nothing on it can be closer, so a row that comes first is the next
    nearest."""
    found, reads = [], []
    queue = [(0.0, 1, GIST_ROOT_BLKNO, 0)]         # rows before pages at a tie
    while queue and len(found) < k:
        dist, is_page, blkno, off = heapq.heappop(queue)
        if not is_page:
            found.append(((blkno, off), dist))
            continue
        page = read(blkno)
        reads.append(blkno)
        for it in items(page):
            heapq.heappush(queue, (it.box.distance(x, y), 0 if is_leaf(page) else 1,
                                   it.block, it.offset if is_leaf(page) else 0))
    return found, reads


def penalties(page, box):
    """box_penalty() for each item: by how much its box's area would grow."""
    return [(it.box.union(box).area() - it.box.area(), it.block) for it in items(page)]


def choose(page, box):
    """gistchoose(): the child whose box grows least."""
    return min(penalties(page, box))[1]
