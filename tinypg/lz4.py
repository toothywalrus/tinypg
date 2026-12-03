"""LZ4 block decompression, enough to read what PostgreSQL 19 compresses.

PostgreSQL 19 compresses TOAST values with LZ4 by default when it is built
with it (default_toast_compression = lz4), calling LZ4_compress_default()
from liblz4. tinypg only decompresses: its output would have to match
liblz4's compressor match for match to be byte-identical, and that is a
library to port, not a few lines. tinypg's tables use pglz instead.

An LZ4 block is a series of sequences: a token byte (4 bits of literal
length, 4 bits of match length - 4), more length bytes when a nibble is
15, the literals, then a 2-byte little-endian offset back into the output.
The last sequence has literals only.
"""


def _length(src, sp, n):
    if n == 15:                            # 15 means "more bytes follow"
        while True:
            b = src[sp]
            sp += 1
            n += b
            if b != 255:
                break
    return n, sp


def decompress(src, rawsize):
    out = bytearray()
    sp = 0
    while sp < len(src):
        token = src[sp]
        sp += 1
        lit, sp = _length(src, sp, token >> 4)
        out += src[sp:sp + lit]
        sp += lit
        if sp >= len(src):                 # the last sequence: literals only
            break
        off = src[sp] | src[sp + 1] << 8
        sp += 2
        mlen, sp = _length(src, sp, token & 0x0F)
        for _ in range(mlen + 4):          # may overlap: copy byte by byte
            out.append(out[-off])
    if len(out) != rawsize:
        raise ValueError("compressed lz4 data is corrupt")
    return bytes(out)
