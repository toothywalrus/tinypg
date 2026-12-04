"""Page checksums: pg_checksum_page() (src/include/storage/checksum_impl.h
and checksum_block_internal.h).

The page is read as 64 rows of 32 little-endian uint32s. Each of 32
running sums, started from a fixed offset, takes one column through an
FNV-1a-like step (xor, multiply by the FNV prime, xor with the value
shifted right 17), then two more rounds of zeros; the sums are xored
together, the block number is xored in so that a page written to the wrong
place fails its check, and the result is folded into 1..65535, so a
checksum is never 0. pd_checksum itself counts as 0 while summing.

PostgreSQL computes it when a page is written (FlushBuffer() calls
PageSetChecksum() on the buffer itself) and checks it when a page is read.
"""

import struct

from .page import BLCKSZ

N_SUMS = 32
FNV_PRIME = 16777619
CHECKSUM_BASE_OFFSETS = (
    0x5B1F36E9, 0xB8525960, 0x02AB50AA, 0x1DE66D2A,
    0x79FF467A, 0x9BB9F8A3, 0x217E7CD2, 0x83E13D2C,
    0xF8D4474F, 0xE39EB970, 0x42C6AE16, 0x993216FA,
    0x7B093B5D, 0x98DAFF3C, 0xF718902A, 0x0B1C9CDB,
    0xE58F764B, 0x187636BC, 0x5D7B3BB1, 0xE73DE7DE,
    0x92BEC979, 0xCCA6C0B2, 0x304A0979, 0x85AA43D4,
    0x783125BB, 0x6CA8EAA2, 0xE407EAC6, 0x4B5CFC3E,
    0x9FBF8C76, 0x15CA20BE, 0xF2CA9FD3, 0x959BD756,
)
PD_CHECKSUM_OFFSET = 8          # pd_lsn is 8 bytes, then pd_checksum
WORDS = struct.Struct(f"<{BLCKSZ // 4}I")


def checksum_block(data):
    """pg_checksum_block(): the 32-bit sum of a whole page."""
    words = WORDS.unpack(data)
    sums = list(CHECKSUM_BASE_OFFSETS)
    for i in range(0, len(words), N_SUMS):
        for j in range(N_SUMS):
            tmp = sums[j] ^ words[i + j]
            sums[j] = ((tmp * FNV_PRIME) & 0xFFFFFFFF) ^ (tmp >> 17)
    for _ in range(2):
        for j in range(N_SUMS):
            tmp = sums[j]
            sums[j] = ((tmp * FNV_PRIME) & 0xFFFFFFFF) ^ (tmp >> 17)
    result = 0
    for s in sums:
        result ^= s
    return result


def pg_checksum_page(page, blkno):
    """The 16-bit checksum of page (bytes) as block blkno of its fork."""
    data = bytearray(page)
    data[PD_CHECKSUM_OFFSET:PD_CHECKSUM_OFFSET + 2] = b"\0\0"
    checksum = checksum_block(bytes(data)) ^ blkno
    return checksum % 65535 + 1


def page_set_checksum(page, blkno):
    """PageSetChecksum(): store the checksum in pd_checksum, in place.
    A new (all-zero) page gets none."""
    if any(page[:24]):
        struct.pack_into("<H", page, PD_CHECKSUM_OFFSET, pg_checksum_page(page, blkno))


PD_VALID_FLAG_BITS = 0x0007


def page_is_verified(page, blkno, data_checksums=True):
    """PageIsVerified(), as a buffer read calls it: (ok, computed, stored).
    A page is accepted if its checksum (when checksums are on) matches and
    its header looks sane, or if it is all zeros."""
    flags, lower, upper, special = struct.unpack_from("<HHHH", page, 10)
    stored, = struct.unpack_from("<H", page, PD_CHECKSUM_OFFSET)
    computed = pg_checksum_page(page, blkno) if data_checksums else stored
    if any(page[:24]):                                   # not PageIsNew()
        sane = (flags & ~PD_VALID_FLAG_BITS == 0 and lower <= upper <= special <= BLCKSZ
                and special % 8 == 0)
        if sane and computed == stored:
            return True, computed, stored
    return not any(page), computed, stored
