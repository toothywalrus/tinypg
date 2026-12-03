"""Variable-length values ("varlena"): the length headers of varatt.h.

A varlena is a length word followed by the data. A value PostgreSQL builds
in memory has a 4-byte header; inside a stored tuple a short value gets a
1-byte header instead. On a little-endian machine the low bits of the first
byte say which form it is:

    xxxxxx00  4-byte header, uncompressed; the size is the word >> 2
    xxxxxx10  4-byte header, compressed: the next 4 bytes hold the
              uncompressed size and the compression method
    xxxxxxx1  1-byte header; the size is the byte >> 1 (at most 127)
    00000001  0x01, then a tag byte: a TOAST pointer (VARTAG_ONDISK, 18:
              the value is in the table's TOAST relation)

A pad byte is always 0, which a 1-byte header never is: that is how a
reader can tell padding from the start of a short value.
"""

import struct

VARHDRSZ = 4            # the 4-byte header
VARHDRSZ_SHORT = 1      # the 1-byte header
VARATT_SHORT_MAX = 0x7F  # largest total size a 1-byte header can hold
VARHDRSZ_COMPRESSED = 8  # 4-byte header plus va_tcinfo
VARHDRSZ_EXTERNAL = 2    # 0x01 and the tag
VARTAG_ONDISK = 18
VARLENA_EXTSIZE_BITS = 30  # sizes below, compression method in the top 2 bits
VARLENA_EXTSIZE_MASK = (1 << VARLENA_EXTSIZE_BITS) - 1
TOAST_PGLZ_COMPRESSION_ID, TOAST_LZ4_COMPRESSION_ID = 0, 1

# varatt_external, stored unaligned after the 2-byte external header:
#   va_rawsize (int32, original size with a 4-byte header), va_extinfo
#   (stored size | method << 30), va_valueid, va_toastrelid
VARATT_EXTERNAL = struct.Struct("<iIII")
TOAST_POINTER_SIZE = VARHDRSZ_EXTERNAL + VARATT_EXTERNAL.size    # 18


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


def is_4b_c(datum):
    """VARATT_IS_4B_C(): a 4-byte header, compressed."""
    return datum[0] & 0x03 == 0x02


def is_external(datum):
    """VARATT_IS_EXTERNAL(): a TOAST pointer, 0x01 then a tag byte."""
    return datum[0] == 0x01


def make_compressed(data, rawsize, method):
    """SET_VARSIZE_COMPRESSED() and TOAST_COMPRESS_SET_SIZE_AND_COMPRESS_METHOD():
    header (size << 2 | 0b10), va_tcinfo (rawsize | method << 30), data."""
    return struct.pack("<II", (len(data) + VARHDRSZ_COMPRESSED) << 2 | 0x02,
                       rawsize | method << VARLENA_EXTSIZE_BITS) + bytes(data)


def compressed_parts(datum):
    """(uncompressed size, method, compressed bytes) of an inline compressed value."""
    size = varsize_4b(datum)
    tcinfo = struct.unpack_from("<I", datum, VARHDRSZ)[0]
    return (tcinfo & VARLENA_EXTSIZE_MASK, tcinfo >> VARLENA_EXTSIZE_BITS,
            bytes(datum[VARHDRSZ_COMPRESSED:size]))


def make_toast_pointer(rawsize, extinfo, valueid, toastrelid):
    """SET_VARTAG_EXTERNAL(VARTAG_ONDISK) and the varatt_external after it."""
    return bytes([0x01, VARTAG_ONDISK]) + VARATT_EXTERNAL.pack(rawsize, extinfo, valueid, toastrelid)


def toast_pointer(datum):
    """VARATT_EXTERNAL_GET_POINTER(): rawsize, extinfo, valueid, toastrelid."""
    assert datum[1] == VARTAG_ONDISK, "only on-disk TOAST pointers are stored"
    return VARATT_EXTERNAL.unpack_from(datum, VARHDRSZ_EXTERNAL)


def varsize_any(datum):
    """VARSIZE_ANY(): the stored size, header included."""
    if is_external(datum):
        return TOAST_POINTER_SIZE
    return varsize_short(datum) if is_short(datum) else varsize_4b(datum)


def vardata_any(datum):
    """VARDATA_ANY(): the bytes after the header, whichever header it is."""
    if is_short(datum):
        return datum[VARHDRSZ_SHORT:varsize_short(datum)]
    return datum[VARHDRSZ:varsize_4b(datum)]
