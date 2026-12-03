"""Heap tuples: a 23-byte header, an optional null bitmap, then the columns.

The header mirrors HeapTupleHeaderData in src/include/access/htup_details.h,
field for field and byte for byte. The columns are laid out as
heap_fill_tuple() and fill_val() in src/backend/access/common/heaptuple.c
lay them out: each value aligned to its type's typalign, nulls taking no
space at all, short varlenas with a 1-byte header and no alignment.
What tinypg leaves out: TOAST, and every infomask bit it has no use for yet.
"""

import struct
from typing import NamedTuple

from . import varatt
from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, maxalign
from .types import ALIGN, Type, lookup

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


class Attr(NamedTuple):
    """One column of a table: pg_attribute's name, type and attstorage."""
    name: str
    type: Type
    storage: str


def make_desc(specs):
    """A tuple descriptor from column specs: "int", "text:p" (a type and a
    storage), a dict {"name", "type", "storage"}, or an Attr."""
    desc = []
    for i, s in enumerate(specs):
        if isinstance(s, Attr):
            desc.append(s)
            continue
        if isinstance(s, str):
            typ, _, storage = s.partition(":")
            s = {"type": typ, "storage": storage}
        t = lookup(s["type"])
        desc.append(Attr(s.get("name") or f"c{i + 1}", t, s.get("storage") or t.storage))
    return desc


def align(off, n):
    """TYPEALIGN(): round off up to a multiple of n (a power of two)."""
    return (off + n - 1) & ~(n - 1)


def to_datum(value, att):
    """The value as PostgreSQL holds it in memory before building a tuple:
    fixed-length types as their bytes, varlenas with a 4-byte header."""
    raw = att.type.encode(value)
    return varatt.make_4b(raw) if att.type.len == -1 else raw


def fill_val(data, datum, att):
    """fill_val(): append one non-null value to the data area.

    Returns how it was stored: (start of any padding, start of the value,
    end, form), the form being "fixed", "1b", "1b-converted" or "4b".
    """
    pad_from = len(data)
    if att.type.len > 0:                               # fixed length
        form = "fixed"
        data += bytes(align(len(data), ALIGN[att.type.align]) - len(data))
    elif varatt.is_short(datum):                       # already short: no alignment
        form = "1b"
    elif att.storage != "p" and varatt.can_make_short(datum):
        form, datum = "1b-converted", varatt.make_short(datum)   # no alignment
    else:                                              # 4-byte header, aligned
        form = "4b"
        data += bytes(align(len(data), ALIGN[att.type.align]) - len(data))
    start = len(data)
    data += datum
    return pad_from, start, len(data), form


def fill_tuple(values, desc):
    """heap_fill_tuple(): the data area, the null bitmap (or None), the
    infomask bits, and where each value went (for trace-layout)."""
    data = bytearray()
    infomask = 0
    bitmap = None
    placed = []
    if any(v is None for v in values):
        infomask |= HEAP_HASNULL
        bitmap = bytearray((len(values) + 7) // 8)    # BITMAPLEN(natts)
    for i, (value, att) in enumerate(zip(values, desc)):
        if value is None:
            placed.append(None)           # a 0 bit in the bitmap, no bytes
            continue
        if bitmap is not None:
            bitmap[i // 8] |= 1 << (i % 8)
        if att.type.len == -1:
            infomask |= HEAP_HASVARWIDTH
        placed.append(fill_val(data, to_datum(value, att), att))
    return data, bitmap, infomask, placed


def form_tuple(values, desc, xmin, cid=0):
    """heap_form_tuple() plus heap_prepare_insert(): a tuple ready to store.

    t_ctid is left zero; the page sets it once the tuple has a place.
    """
    desc = make_desc(desc)
    if len(values) != len(desc):
        raise ValueError("one value per column")
    data, bitmap, infomask, _ = fill_tuple(values, desc)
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


def deform_tuple(tup, desc):
    """heap_deform_tuple(): the column values back from a stored tuple.

    Offsets count from t_hoff, which is MAXALIGNed, so aligning them is the
    same as aligning the address. A varlena column may or may not have been
    aligned when it was stored; the reader peeks at the byte, as
    att_pointer_alignby() does: 0 is padding (or the first byte of an
    already aligned 4-byte header), anything else is a header right here.
    """
    desc = make_desc(desc)
    h = read_header(tup)
    natts = h["infomask2"] & HEAP_NATTS_MASK
    data = memoryview(tup)[h["hoff"]:]
    bitmap = None
    if h["infomask"] & HEAP_HASNULL:
        bitmap = tup[SIZEOF_HEAP_TUPLE_HEADER:SIZEOF_HEAP_TUPLE_HEADER + (natts + 7) // 8]
    off, values = 0, []
    for i, att in enumerate(desc[:natts]):
        if bitmap is not None and not bitmap[i // 8] & (1 << (i % 8)):
            values.append(None)
            continue
        if att.type.len > 0:
            off = align(off, ALIGN[att.type.align])
            values.append(att.type.decode(data[off:off + att.type.len]))
            off += att.type.len
            continue
        if data[off] == 0:                        # a pad byte: align
            off = align(off, ALIGN[att.type.align])
        datum = data[off:]
        values.append(att.type.decode(varatt.vardata_any(datum)))
        off += varatt.varsize_any(datum)
    return values
