"""Heap tuples: a 23-byte header, an optional null bitmap, then the columns.

The header mirrors HeapTupleHeaderData in src/include/access/htup_details.h,
field for field and byte for byte. Columns are int (int4) and text, encoded
as src/backend/access/common/heaptuple.c encodes them. What tinypg leaves
out: other types, TOAST, and every infomask bit it has no use for yet.
"""

import struct

from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, maxalign

# HeapTupleHeaderData, packed as on disk (no padding between fields):
#   t_xmin t_xmax t_cid | t_ctid: bi_hi bi_lo ip_posid |
#   t_infomask2 t_infomask t_hoff
TUPLE_HEADER = struct.Struct("<IIIHHHHHB")
SIZEOF_HEAP_TUPLE_HEADER = TUPLE_HEADER.size    # 23

# t_infomask bits tinypg sets (htup_details.h has the full list)
HEAP_HASNULL = 0x0001        # there is a null bitmap
HEAP_HASVARWIDTH = 0x0002    # some column is variable width
HEAP_XMAX_INVALID = 0x0800   # nobody deleted or locked this tuple
# t_infomask2: the low 11 bits are the number of columns
HEAP_NATTS_MASK = 0x07FF

# MaxHeapTuplesPerPage: as many line pointers as fit with empty tuples.
MAX_HEAP_TUPLES_PER_PAGE = ((BLCKSZ - SIZE_OF_PAGE_HEADER)
                            // (maxalign(SIZEOF_HEAP_TUPLE_HEADER)
                                + SIZE_OF_ITEM_ID))              # 291
# TOAST_TUPLE_THRESHOLD: above this PostgreSQL compresses or moves values
# out of line (TOAST), so a tuple's bytes would no longer match.
TOAST_TUPLE_THRESHOLD = 2032

VARATT_SHORT_MAX = 0x7F


def align(off, n):
    return (off + n - 1) & ~(n - 1)


def encode_columns(values, types):
    """The data area, the null bitmap (or None) and the infomask bits."""
    data = bytearray()
    infomask = 0
    bitmap = None
    if any(v is None for v in values):
        infomask |= HEAP_HASNULL
        bitmap = bytearray((len(values) + 7) // 8)
    for i, (value, typ) in enumerate(zip(values, types)):
        if value is None:
            continue                      # a 0 bit in the bitmap, no bytes
        if bitmap is not None:
            bitmap[i // 8] |= 1 << (i % 8)
        if typ == "int":                  # int4: 4 bytes, 4-byte aligned
            data += bytes(align(len(data), 4) - len(data))
            data += struct.pack("<i", value)
        elif typ == "text":
            raw = value.encode("utf-8")
            infomask |= HEAP_HASVARWIDTH
            if len(raw) + 1 <= VARATT_SHORT_MAX:
                # 1-byte varlena header: (total length << 1) | 1, unaligned
                data += bytes([(len(raw) + 1) << 1 | 1]) + raw
            else:
                # 4-byte varlena header: total length << 2, 4-byte aligned
                data += bytes(align(len(data), 4) - len(data))
                data += struct.pack("<I", (len(raw) + 4) << 2) + raw
        else:
            raise ValueError(f"tinypg has no type {typ!r}")
    return data, bitmap, infomask


def form_tuple(values, types, xmin, cid=0):
    """heap_form_tuple() plus heap_prepare_insert(): a tuple ready to store.

    t_ctid is left zero; the page sets it once the tuple has a place.
    """
    if len(values) != len(types):
        raise ValueError("one value per column")
    data, bitmap, infomask = encode_columns(values, types)
    hoff = maxalign(SIZEOF_HEAP_TUPLE_HEADER + len(bitmap or b""))
    tup = bytearray(hoff + len(data))
    TUPLE_HEADER.pack_into(tup, 0, xmin, 0, cid, 0, 0, 0,
                           len(values) & HEAP_NATTS_MASK,
                           infomask | HEAP_XMAX_INVALID, hoff)
    if bitmap:
        tup[SIZEOF_HEAP_TUPLE_HEADER:SIZEOF_HEAP_TUPLE_HEADER + len(bitmap)] = bitmap
    tup[hoff:] = data
    if len(tup) > TOAST_TUPLE_THRESHOLD:
        raise ValueError(f"{len(tup)}-byte tuple would be TOASTed")
    return tup


def read_header(tup):
    """The header fields as a dict, ctid as (block, offset)."""
    (xmin, xmax, cid, bi_hi, bi_lo, posid,
     infomask2, infomask, hoff) = TUPLE_HEADER.unpack_from(tup, 0)
    return {"xmin": xmin, "xmax": xmax, "cid": cid,
            "ctid": (bi_hi << 16 | bi_lo, posid),
            "infomask2": infomask2, "infomask": infomask, "hoff": hoff}


def set_ctid(tup, block, offnum):
    """Write t_ctid in place (12 bytes into the header)."""
    struct.pack_into("<HHH", tup, 12, block >> 16, block & 0xFFFF, offnum)


def decode_columns(tup, types):
    """The column values back from a stored tuple."""
    h = read_header(tup)
    natts = h["infomask2"] & HEAP_NATTS_MASK
    bitmap = None
    if h["infomask"] & HEAP_HASNULL:
        bitmap = tup[SIZEOF_HEAP_TUPLE_HEADER:SIZEOF_HEAP_TUPLE_HEADER + (natts + 7) // 8]
    off, values = h["hoff"], []
    for i, typ in enumerate(types[:natts]):
        if bitmap is not None and not bitmap[i // 8] & (1 << (i % 8)):
            values.append(None)
            continue
        if typ == "int":
            off = h["hoff"] + align(off - h["hoff"], 4)
            values.append(struct.unpack_from("<i", tup, off)[0])
            off += 4
        else:
            if tup[off] & 1:                       # 1-byte header
                size = tup[off] >> 1
                values.append(bytes(tup[off + 1:off + size]).decode())
            else:                                  # 4-byte header, aligned
                off = h["hoff"] + align(off - h["hoff"], 4)
                size = struct.unpack_from("<I", tup, off)[0] >> 2
                values.append(bytes(tup[off + 4:off + size]).decode())
            off += size
    return values
