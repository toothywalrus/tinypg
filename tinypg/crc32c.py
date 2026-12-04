"""CRC-32C (Castagnoli), the checksum of every WAL record (pg_crc32c.h).

PostgreSQL computes it with the CPU's CRC instructions where there are
some; this is the plain table-driven version, the same function. Python's
zlib.crc32 is a different polynomial, so it can't be used.

crc32c(b, crc32c(a)) == crc32c(a + b), as with zlib.crc32: PostgreSQL's
INIT_CRC32C, COMP_CRC32C and FIN_CRC32C rolled into one call.
"""

POLY = 0x82F63B78          # 0x1EDC6F41, bit-reversed

TABLE = []
for n in range(256):
    c = n
    for _ in range(8):
        c = (c >> 1) ^ POLY if c & 1 else c >> 1
    TABLE.append(c)


def crc32c(data, crc=0):
    crc ^= 0xFFFFFFFF
    for b in data:
        crc = TABLE[(crc ^ b) & 0xFF] ^ (crc >> 8)
    return crc ^ 0xFFFFFFFF
