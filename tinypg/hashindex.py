"""Hash indexes, laid out and grown as PostgreSQL 19's hash access method
lays them out and grows them (lesson 20).

A hash index keeps, for each row, the 32-bit hash of the key and the row's
TID. The hash picks one of the index's buckets; a bucket is a page, plus
overflow pages chained to it when it is full. When the average bucket
holds more than the fill factor, one more bucket is added, and one
existing bucket, the next in order, is split between itself and the new
one: linear hashing (README in src/backend/access/hash).

Here:
  - hash_int4(): hash_bytes_uint32() of common/hashfn.c;
  - the metapage, bucket, overflow and bitmap pages, and the arithmetic
    from a bucket or an overflow page to a block number (hashpage.c,
    hashutil.c, hashovfl.c);
  - doinsert(), with the overflow page it may add and the split it may
    cause: _hash_expandtable(), _hash_splitbucket(), hashbucketcleanup()
    and _hash_squeezebucket();
  - search(): the TIDs whose hash is the key's.

tinypg's hash index has one key column of type int4. Not here: locks and
splits interrupted half-way, dead items, VACUUM, the cached metapage, more
than one bitmap page, and CREATE INDEX on a table with rows in it, which
starts with enough buckets for them.
"""

import struct
from typing import NamedTuple

from .btdedup import page_index_multi_delete
from .btree import ITUP_HEADER, SIZE_OF_ITUP, add_item, with_info
from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, Page, maxalign

INVALID = 0xFFFFFFFF                     # InvalidBlockNumber, InvalidBucket
HASH_MAGIC, HASH_VERSION = 0x6440640, 4
HASH_PAGE_ID = 0xFF80
HASHINT4 = 450                           # the OID of hashint4() in pg_proc

# hasho_flag
LH_UNUSED_PAGE, LH_OVERFLOW_PAGE, LH_BUCKET_PAGE = 0, 1, 2
LH_BITMAP_PAGE, LH_META_PAGE = 4, 8
LH_BUCKET_BEING_POPULATED, LH_BUCKET_BEING_SPLIT, LH_BUCKET_NEEDS_SPLIT_CLEANUP = 16, 32, 64

INDEX_MOVED_BY_SPLIT = 0x2000            # INDEX_AM_RESERVED_BIT of t_info
OPAQUE = struct.Struct("<IIIHH")         # HashPageOpaqueData
META = struct.Struct("<IIdHHHHIIIIIII")  # HashMetaPageData up to hashm_procid
MAX_SPLITPOINTS, MAX_BITMAPS = 98, 1024
SIZE_OF_META = maxalign(META.size + 4 * (MAX_SPLITPOINTS + MAX_BITMAPS))
ONE_PHASE_GROUPS = 10
BITMAP_BYTES = 4096                      # the largest power of 2 that fits a page
DEFAULT_FILLFACTOR = 75
KEY = struct.Struct("<I")


# -- the hash function (common/hashfn.c) --

def _rot(x, k):
    return (x << k | x >> (32 - k)) & 0xFFFFFFFF


def hash_int4(k):
    """hashint4(): hash_bytes_uint32(), Bob Jenkins' hash of one word."""
    a = b = c = (0x9E3779B9 + 4 + 3923095) & 0xFFFFFFFF
    a = (a + k) & 0xFFFFFFFF
    for x, y, r in (("c", "b", 14), ("a", "c", 11), ("b", "a", 25), ("c", "b", 16),
                    ("a", "c", 4), ("b", "a", 14), ("c", "b", 24)):
        v = {"a": a, "b": b, "c": c}
        new = ((v[x] ^ v[y]) - _rot(v[y], r)) & 0xFFFFFFFF
        a, b, c = (new if x == n else v[n] for n in "abc")
    return c


# -- from a hash to a bucket, and from a bucket to a block --

def hash_to_bucket(h, maxbucket, highmask, lowmask):
    """_hash_hashkey2bucket(): enough low bits of the hash for the table's
    next power of two; a bucket that does not exist yet is still part of
    the one it will split from, which has one bit less."""
    bucket = h & highmask
    if bucket > maxbucket:
        bucket &= lowmask
    return bucket


def ceil_log2(n):
    return (n - 1).bit_length()


def spare_index(nbuckets):
    """_hash_spareindex(): the splitpoint phase bucket nbuckets - 1 was
    allocated in. Every doubling is one phase up to 512 buckets, four
    from there on."""
    group = ceil_log2(nbuckets)
    if group < ONE_PHASE_GROUPS:
        return group
    return (ONE_PHASE_GROUPS + (group - ONE_PHASE_GROUPS) * 4
            + ((nbuckets - 1) >> (group - 3) & 3))


def total_buckets(phase):
    """_hash_get_totalbuckets(): buckets allocated up to a phase."""
    if phase < ONE_PHASE_GROUPS:
        return 1 << phase
    group = ONE_PHASE_GROUPS + (phase - ONE_PHASE_GROUPS >> 2)
    before = 1 << (group - 1)
    return before + (before >> 2) * ((phase - ONE_PHASE_GROUPS & 3) + 1)


class Meta(NamedTuple):
    """The metapage's contents (HashMetaPageData), unused tails left out."""
    ntuples: float
    ffactor: int
    maxbucket: int
    highmask: int
    lowmask: int
    ovflpoint: int
    firstfree: int
    nmaps: int
    spares: list
    mapp: list

    def bucket_of(self, h):
        return hash_to_bucket(h, self.maxbucket, self.highmask, self.lowmask)

    def bucket_block(self, bucket):
        """BUCKET_TO_BLKNO(): the metapage and the overflow pages that were
        allocated before this bucket's phase come before it."""
        return bucket + (self.spares[spare_index(bucket + 1) - 1] if bucket else 0) + 1

    def overflow_block(self, bitno):
        """bitno_to_blkno(): overflow page number bitno, counting from 0."""
        n, i = bitno + 1, 1
        while i < self.ovflpoint and n > self.spares[i]:
            i += 1
        return total_buckets(i) + n

    def overflow_bit(self, blkno):
        """_hash_ovflblkno_to_bitno(), the other way."""
        for i in range(1, self.ovflpoint + 1):
            n = blkno - total_buckets(i)
            if n <= 0:
                break
            if self.spares[i - 1] < n <= self.spares[i]:
                return n - 1
        raise ValueError(f"invalid overflow block number {blkno}")


# -- pages --

class Opaque(NamedTuple):
    prev: int                            # a bucket page: maxbucket at its last split
    next: int
    bucket: int
    flag: int
    page_id: int = HASH_PAGE_ID


def opaque(page):
    return Opaque(*OPAQUE.unpack_from(page.data, BLCKSZ - OPAQUE.size))


def set_opaque(page, **changes):
    OPAQUE.pack_into(page.data, BLCKSZ - OPAQUE.size, *opaque(page)._replace(**changes))


def pageinit(page, prev=INVALID, next=INVALID, bucket=INVALID, flag=LH_UNUSED_PAGE):
    """_hash_pageinit(), and the special space its callers fill in."""
    page.init(OPAQUE.size)
    set_opaque(page, prev=prev, next=next, bucket=bucket, flag=flag, page_id=HASH_PAGE_ID)


def new_page(**fields):
    page = Page()
    pageinit(page, **fields)
    return page


def read_meta(page):
    (magic, version, ntuples, ffactor, _, _, _, maxbucket, highmask, lowmask, ovflpoint,
     firstfree, nmaps, _) = META.unpack_from(page.data, SIZE_OF_PAGE_HEADER)
    assert magic == HASH_MAGIC and version == HASH_VERSION
    pos = SIZE_OF_PAGE_HEADER + META.size
    spares = list(struct.unpack_from(f"<{MAX_SPLITPOINTS}I", page.data, pos))
    mapp = list(struct.unpack_from(f"<{MAX_BITMAPS}I", page.data, pos + 4 * MAX_SPLITPOINTS))
    return Meta(ntuples, ffactor, maxbucket, highmask, lowmask, ovflpoint, firstfree, nmaps,
                spares, mapp)


def write_meta(page, m):
    bsize = BLCKSZ - SIZE_OF_PAGE_HEADER - OPAQUE.size
    META.pack_into(page.data, SIZE_OF_PAGE_HEADER, HASH_MAGIC, HASH_VERSION, m.ntuples, m.ffactor,
                   bsize, BITMAP_BYTES, BITMAP_BYTES.bit_length() + 2, m.maxbucket, m.highmask,
                   m.lowmask, m.ovflpoint, m.firstfree, m.nmaps, HASHINT4)
    struct.pack_into(f"<{MAX_SPLITPOINTS + MAX_BITMAPS}I", page.data,
                     SIZE_OF_PAGE_HEADER + META.size, *m.spares, *m.mapp)


def form_tuple(h, heap_tid):
    """The index tuple: the row's TID and the key's hash, not the key."""
    t = bytearray(maxalign(SIZE_OF_ITUP + KEY.size))
    ITUP_HEADER.pack_into(t, 0, heap_tid[0] >> 16, heap_tid[0] & 0xFFFF, heap_tid[1], len(t))
    KEY.pack_into(t, SIZE_OF_ITUP, h)
    return bytes(t)


def hash_of(t):
    return KEY.unpack_from(t, SIZE_OF_ITUP)[0]


def tid_of(t):
    hi, lo, off, _ = ITUP_HEADER.unpack_from(t, 0)
    return hi << 16 | lo, off


def moved_by_split(t):
    return bool(ITUP_HEADER.unpack_from(t, 0)[3] & INDEX_MOVED_BY_SPLIT)


def items(page):
    return [page.get_item(n) for n in range(1, page.max_offset() + 1)]


def binsearch(page, h):
    """_hash_binsearch(): the first item with a hash >= h."""
    lower, upper = 1, page.max_offset() + 1
    while upper > lower:
        off = (upper + lower) // 2
        if hash_of(page.get_item(off)) < h:
            lower = off + 1
        else:
            upper = off
    return lower


def room_for(page, n):
    """PageGetFreeSpaceForMultipleTuples(): free bytes after n more line
    pointers."""
    h = page.header()
    return max(0, h.upper - h.lower - n * SIZE_OF_ITEM_ID)


def add_tuples(page, tuples):
    """_hash_pgaddmultitup(): each to its place in hash order; returns the
    offset numbers."""
    offs = []
    for t in tuples:
        offs.append(binsearch(page, hash_of(t)))
        assert add_item(page, t, offs[-1])
    return offs


# -- the index --

class HashIndex:
    """pages is a list indexed by block number. on_event(kind, **facts), if
    given, hears of every WAL record PostgreSQL would write, as the
    function that writes it describes it."""

    def __init__(self, pages=None, fillfactor=DEFAULT_FILLFACTOR, on_event=None):
        self.on_event = on_event or (lambda kind, **facts: None)
        if pages is not None:
            self.pages = pages
            return
        # _hash_init() for an empty table: two buckets and a bitmap page.
        itemsz = maxalign(SIZE_OF_ITUP) + maxalign(KEY.size) + SIZE_OF_ITEM_ID
        meta = Meta(0.0, max(10, BLCKSZ * fillfactor // 100 // itemsz), maxbucket=1, highmask=3,
                    lowmask=1, ovflpoint=1, firstfree=0, nmaps=1,
                    spares=[0, 1] + [0] * (MAX_SPLITPOINTS - 2),
                    mapp=[3] + [0] * (MAX_BITMAPS - 1))
        metapage = new_page(flag=LH_META_PAGE)
        metapage.set_header(lower=SIZE_OF_PAGE_HEADER + SIZE_OF_META)
        write_meta(metapage, meta)
        bitmap = new_page(flag=LH_BITMAP_PAGE)
        bitmap.data[SIZE_OF_PAGE_HEADER:SIZE_OF_PAGE_HEADER + BITMAP_BYTES] = b"\xff" * BITMAP_BYTES
        bitmap.set_header(lower=SIZE_OF_PAGE_HEADER + BITMAP_BYTES)
        self.pages = [metapage, *(new_page(prev=1, bucket=b, flag=LH_BUCKET_PAGE)
                                  for b in range(2)), bitmap]

    def meta(self):
        return read_meta(self.pages[0])

    def set_meta(self, **changes):
        write_meta(self.pages[0], self.meta()._replace(**changes))

    def set_spare(self, i, value, **changes):
        spares = self.meta().spares
        spares[i] = value
        self.set_meta(spares=spares, **changes)

    def getnewbuf(self, blkno, **fields):
        """_hash_getnewbuf(): the page after the last one, or one already
        in the file."""
        assert blkno <= len(self.pages)
        if blkno == len(self.pages):
            self.pages.append(None)
        self.pages[blkno] = new_page(**fields)

    def chain(self, bucket):
        """The block numbers of a bucket's pages, the bucket page first."""
        blocks = [self.meta().bucket_block(bucket)]
        while (n := opaque(self.pages[blocks[-1]]).next) != INVALID:
            blocks.append(n)
        return blocks


def search(index, key):
    """What an index scan for = key returns: the TIDs of every entry with
    the key's hash, and the blocks read. A different key can have the same
    hash, so the executor compares the rows' keys again."""
    h = hash_int4(key)
    found, read = [], []
    for blkno in index.chain(index.meta().bucket_of(h)):
        page = index.pages[blkno]
        read.append(blkno)
        for off in range(binsearch(page, h), page.max_offset() + 1):
            t = page.get_item(off)
            if hash_of(t) != h:
                break
            found.append(tid_of(t))
    return found, read


# -- inserting --

def doinsert(index, key, heap_tid):
    """_hash_doinsert(): onto the first page of the bucket's chain with
    room, or a new overflow page; then one split if the index is now
    fuller than the fill factor."""
    itup = form_tuple(hash_int4(key), heap_tid)
    bucket = index.meta().bucket_of(hash_of(itup))
    blkno = index.meta().bucket_block(bucket)
    while index.pages[blkno].free_space() < len(itup):
        nextblk = opaque(index.pages[blkno]).next
        blkno = nextblk if nextblk != INVALID else add_overflow_page(index, blkno)
    off, = add_tuples(index.pages[blkno], [itup])
    m = index.meta()
    index.set_meta(ntuples=m.ntuples + 1)
    index.on_event("INSERT", off=off, blocks=[blkno, 0])
    if m.ntuples + 1 > m.ffactor * (m.maxbucket + 1):
        expand_table(index)


def add_overflow_page(index, blkno):
    """_hash_addovflpage(): chain a page to blkno, the last of its bucket:
    the first free one in the bitmap, else a new one at the end."""
    m = index.meta()
    nbits = m.spares[m.ovflpoint]
    bitmap = index.pages[m.mapp[0]]
    bit = next((b for b in range(m.firstfree & ~31, nbits) if not get_bit(bitmap, b)), None)
    recycled = bit is not None
    if recycled:
        new = m.overflow_block(bit)
        set_bit(bitmap, bit, 1)
    else:
        assert nbits < BITMAP_BYTES * 8, "a second bitmap page: not in tinypg"
        bit = nbits
        new = m.overflow_block(bit)
        index.set_spare(m.ovflpoint, nbits + 1)
    index.set_meta(firstfree=bit + 1)
    bucket = opaque(index.pages[blkno]).bucket
    index.getnewbuf(new, prev=blkno, bucket=bucket, flag=LH_OVERFLOW_PAGE)
    set_opaque(index.pages[blkno], next=new)
    index.on_event("ADD_OVFL_PAGE", bucket=bucket, recycled=recycled,
                   blocks=[new, blkno] + ([m.mapp[0]] if recycled else []) + [0])
    return new


def get_bit(bitmap, bit):
    return bitmap.data[SIZE_OF_PAGE_HEADER + bit // 8] >> bit % 8 & 1


def set_bit(bitmap, bit, value):
    pos = SIZE_OF_PAGE_HEADER + bit // 8
    bitmap.data[pos] = bitmap.data[pos] & ~(1 << bit % 8) | value << bit % 8


# -- splitting --

def expand_table(index):
    """_hash_expandtable(): add bucket maxbucket + 1. The bucket to split
    is the one the new number's low bits name, whether it is full or not."""
    m = index.meta()
    new = m.maxbucket + 1
    old = new & m.lowmask
    oblk, nblk = m.bucket_block(old), m.bucket_block(new)
    phase = spare_index(new + 1)
    if phase > m.ovflpoint:
        # _hash_alloc_buckets(): room for the whole phase, its last page
        # initialized, the ones between still zeros.
        while len(index.pages) < nblk + total_buckets(phase) - new:
            index.pages.append(Page(bytes(BLCKSZ)))
        pageinit(index.pages[-1])
        index.set_spare(phase, m.spares[m.ovflpoint], ovflpoint=phase)
    index.getnewbuf(nblk, prev=new, bucket=new, flag=LH_BUCKET_PAGE)
    index.set_meta(maxbucket=new)
    if new > m.highmask:
        index.set_meta(lowmask=m.highmask, highmask=new | m.highmask)
    set_opaque(index.pages[oblk], prev=new)
    index.on_event("SPLIT_ALLOCATE_PAGE", old=old, new=new, masks=new > m.highmask,
                   splitpoint=phase > m.ovflpoint, blocks=[oblk, nblk, 0])
    split_bucket(index, old, new, oblk, nblk)


def split_bucket(index, old, new, oblk, nblk):
    """_hash_splitbucket(): copy every tuple that now belongs to the new
    bucket there, marked as moved; then hashbucketcleanup() deletes the
    originals and squeezes the old bucket."""
    m = index.meta()
    batch, wblk = [], nblk

    def flush():
        add_tuples(index.pages[wblk], batch)
        index.on_event("SPLIT_PAGE", ntups=len(batch), blocks=[wblk])
        batch.clear()

    chain = index.chain(old)
    for blkno in chain:
        for t in items(index.pages[blkno]):
            if m.bucket_of(hash_of(t)) == new:
                t = with_info(t, ITUP_HEADER.unpack_from(t, 0)[3] | INDEX_MOVED_BY_SPLIT)
                if room_for(index.pages[wblk], len(batch) + 1) < sum(map(len, batch)) + len(t):
                    flush()
                    wblk = add_overflow_page(index, wblk)
                batch.append(t)
    flush()
    index.on_event("SPLIT_COMPLETE", old=old, new=new, blocks=[oblk, nblk])
    dirty = False
    for blkno in chain:
        page = index.pages[blkno]
        gone = [n for n, t in enumerate(items(page), 1) if m.bucket_of(hash_of(t)) != old]
        if gone:
            page_index_multi_delete(page, gone)
            dirty = True
            index.on_event("DELETE", ndeleted=len(gone), primary=blkno == oblk,
                           blocks=[blkno] if blkno == oblk else [oblk, blkno])
    index.on_event("SPLIT_CLEANUP", blocks=[oblk])
    if dirty:
        squeeze_bucket(index, old)


def squeeze_bucket(index, bucket):
    """_hash_squeezebucket(): move tuples from the chain's last page to the
    first with room, and free the pages that empties."""
    chain = index.chain(bucket)
    w = 0
    while len(chain) > 1:
        r = len(chain) - 1
        rpage = index.pages[chain[r]]
        batch = []
        rescan = False
        for t in items(rpage):
            while room_for(index.pages[chain[w]], len(batch) + 1) < sum(map(len, batch)) + len(t):
                if batch:
                    add_tuples(index.pages[chain[w]], batch)
                    page_index_multi_delete(rpage, list(range(1, len(batch) + 1)))
                    index.on_event("MOVE_PAGE_CONTENTS", ntups=len(batch), primary=w == 0,
                                   blocks=([] if w == 0 else [chain[0]]) + [chain[w], chain[r]])
                    rescan = True
                w += 1
                if w == r:
                    return
                batch = []
                if rescan:
                    break
            if rescan:
                break
            batch.append(t)
        if rescan:
            continue
        free_overflow_page(index, chain, w, batch)
        chain.pop()
        if w == len(chain) - 1:
            return


def free_overflow_page(index, chain, w, batch):
    """_hash_freeovflpage(): the last tuples of the chain's last page go to
    page w; the page leaves the chain and its bit is cleared."""
    wpage, blkno, prev = index.pages[chain[w]], chain[-1], chain[-2]
    add_tuples(wpage, batch)
    pageinit(index.pages[blkno])
    set_opaque(index.pages[prev], next=INVALID)
    m = index.meta()
    bit = m.overflow_bit(blkno)
    set_bit(index.pages[m.mapp[0]], bit, 0)
    lower = bit < m.firstfree
    if lower:
        index.set_meta(firstfree=bit)
    blocks = [] if w == 0 else [chain[0]]
    if batch or w == 0 or w == len(chain) - 2:
        blocks.append(chain[w])
    blocks.append(blkno)
    if w != len(chain) - 2:
        blocks.append(prev)
    index.on_event("SQUEEZE_PAGE", ntups=len(batch), prev=prev, primary=w == 0,
                   same_prev=w == len(chain) - 2, freed=blkno,
                   blocks=blocks + [m.mapp[0]] + ([0] if lower else []))


# -- what pg_waldump prints (hashdesc.c) --

def describe(kind, f):
    """A WAL record as "TYPE details @blocks", the details in hash_desc()'s
    words."""
    def tf(x):
        return "T" if x else "F"
    details = {
        "INSERT": lambda: f"off {f['off']}",
        "ADD_OVFL_PAGE": lambda: f"bmsize {BITMAP_BYTES}, bmpage_found {tf(f['recycled'])}",
        "SPLIT_ALLOCATE_PAGE": lambda: (
            f"new_bucket {f['new']}, old_bucket_flag {LH_BUCKET_PAGE | LH_BUCKET_BEING_SPLIT},"
            f" new_bucket_flag {LH_BUCKET_PAGE | LH_BUCKET_BEING_POPULATED},"
            f" meta_page_masks_updated {tf(f['masks'])}, issplitpoint_changed {tf(f['splitpoint'])}"),
        "SPLIT_COMPLETE": lambda: (
            f"old_bucket_flag {LH_BUCKET_PAGE | LH_BUCKET_NEEDS_SPLIT_CLEANUP},"
            f" new_bucket_flag {LH_BUCKET_PAGE}"),
        "DELETE": lambda: f"clear_dead_marking F, is_primary {tf(f['primary'])}",
        "MOVE_PAGE_CONTENTS": lambda: f"ntups {f['ntups']}, is_primary {tf(f['primary'])}",
        "SQUEEZE_PAGE": lambda: (
            f"prevblkno {f['prev']}, nextblkno {INVALID}, ntups {f['ntups']},"
            f" is_primary {tf(f['primary'])}, is_previous {tf(f['same_prev'])}"),
    }.get(kind, lambda: "")()
    return f"{kind} {details} @{','.join(map(str, f['blocks']))}".replace("  ", " ")
