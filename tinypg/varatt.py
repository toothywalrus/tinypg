"""Variable-length values ("varlena"): the length headers of varatt.h.

A varlena is a length word followed by the data. In memory PostgreSQL
always gives it a 4-byte header; inside a stored tuple a short value gets a
1-byte header instead. On a little-endian machine the low bits of the first
byte say which form it is:

    xxxxxx00  4-byte header, uncompressed; the size is the word >> 2
    xxxxxxx1  1-byte header; the size is the byte >> 1 (at most 127)
    00000001  1-byte header 0x01: a TOAST pointer (lesson 3)

A pad byte is always 0, which a 1-byte header never is: that is how a
reader can tell padding from the start of a short value.
"""

import struct

VARHDRSZ = 4            # the 4-byte header
VARHDRSZ_SHORT = 1      # the 1-byte header
VARATT_SHORT_MAX = 0x7F  # largest total size a 1-byte header can hold


def make_4b(payload):
    """SET_VARSIZE(): a 4-byte header (total size << 2) and the payload."""
    return struct.pack("<I", (len(payload) + VARHDRSZ) << 2) + bytes(payload)


def is_short(datum):
    """VARATT_IS_1B(): the low bit of the first byte is 1."""
    return datum[0] & 0x01 == 0x01


def is_4b_u(datum):
    """VARATT_IS_4B_U(): a 4-byte header, uncompressed."""
    return datum[0] & 0x03 == 0x00


def varsize_4b(datum):
    return struct.unpack_from("<I", datum)[0] >> 2


def varsize_short(datum):
    return datum[0] >> 1


def can_make_short(datum):
    """VARATT_CAN_MAKE_SHORT(): uncompressed, and the data plus a 1-byte
    header fits in 127 bytes."""
    return is_4b_u(datum) and varsize_4b(datum) - VARHDRSZ + VARHDRSZ_SHORT <= VARATT_SHORT_MAX


def make_short(datum):
    """SET_VARSIZE_SHORT() plus the copy fill_val() does: the same data
    behind a 1-byte header, (total size << 1) | 1."""
    data = datum[VARHDRSZ:varsize_4b(datum)]
    return bytes([(len(data) + VARHDRSZ_SHORT) << 1 | 0x01]) + bytes(data)


def varsize_any(datum):
    """VARSIZE_ANY(): the stored size, header included."""
    return varsize_short(datum) if is_short(datum) else varsize_4b(datum)


def vardata_any(datum):
    """VARDATA_ANY(): the bytes after the header, whichever header it is."""
    if is_short(datum):
        return datum[VARHDRSZ_SHORT:varsize_short(datum)]
    return datum[VARHDRSZ:varsize_4b(datum)]
