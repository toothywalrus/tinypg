"""Heap tuples: a 23-byte header, an optional null bitmap, then the columns.

The header mirrors HeapTupleHeaderData in src/include/access/htup_details.h,
field for field and byte for byte. The columns are laid out as
heap_fill_tuple() and fill_val() in src/backend/access/common/heaptuple.c
lay them out: each value aligned to its type's typalign, nulls taking no
space at all, short varlenas with a 1-byte header and no alignment.
Values too big for a page are TOAST's (toast.py). What tinypg leaves out:
every infomask bit it has no use for yet.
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
HEAP_HASEXTERNAL = 0x0004    # some column is a TOAST pointer
HEAP_XMIN_COMMITTED = 0x0100 # hint: the inserting transaction committed
HEAP_XMIN_INVALID = 0x0200   # hint: it aborted
HEAP_XMAX_INVALID = 0x0800   # nobody deleted or locked this tuple
# t_infomask2: the low 11 bits are the number of columns
HEAP_NATTS_MASK = 0x07FF

# MaxHeapTuplesPerPage: as many line pointers as fit with empty tuples.
MAX_HEAP_TUPLES_PER_PAGE = ((BLCKSZ - SIZE_OF_PAGE_HEADER)
                            // (maxalign(SIZEOF_HEAP_TUPLE_HEADER)
                                + SIZE_OF_ITEM_ID))              # 291


class Attr(NamedTuple):
    """One column of a table: pg_attribute's name, type, attstorage and
    attcompression ("" for the default, "p" pglz, "l" lz4)."""
    name: str
    type: Type
    storage: str
    compression: str = ""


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
        desc.append(Attr(s.get("name") or f"c{i + 1}", t, s.get("storage") or t.storage,
                         s.get("compression") or ""))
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
    end, form), the form being "fixed", "external", "1b", "1b-converted"
    or "4b".
    """
    pad_from = len(data)
    if att.type.len > 0:                               # fixed length
        form = "fixed"
        data += bytes(align(len(data), ALIGN[att.type.align]) - len(data))
    elif varatt.is_external(datum):                    # TOAST pointer: no alignment
        form = "external"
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


def fill_tuple(datums, desc):
    """heap_fill_tuple(): the data area, the null bitmap (or None), the
    infomask bits, and where each value went (for trace-layout).
    datums are to_datum()'s bytes, or None for NULL."""
    data = bytearray()
    infomask = 0
    bitmap = None
    placed = []
    if any(d is None for d in datums):
        infomask |= HEAP_HASNULL
        bitmap = bytearray((len(datums) + 7) // 8)    # BITMAPLEN(natts)
    for i, (datum, att) in enumerate(zip(datums, desc)):
        if datum is None:
            placed.append(None)           # a 0 bit in the bitmap, no bytes
            continue
        if bitmap is not None:
            bitmap[i // 8] |= 1 << (i % 8)
        if att.type.len == -1:
            infomask |= HEAP_HASVARWIDTH
            if varatt.is_external(datum):
                infomask |= HEAP_HASEXTERNAL
        placed.append(fill_val(data, datum, att))
    return data, bitmap, infomask, placed


def to_datums(values, desc):
    return [None if v is None else to_datum(v, a) for v, a in zip(values, desc)]


def form_tuple(values, desc, xmin, cid=0):
    """heap_form_tuple() plus heap_prepare_insert(): a tuple ready to store.

    t_ctid is left zero; the page sets it once the tuple has a place.
    """
    desc = make_desc(desc)
    if len(values) != len(desc):
        raise ValueError("one value per column")
    return form_tuple_datums(to_datums(values, desc), desc, xmin, cid)


def form_tuple_datums(datums, desc, xmin, cid=0):
    """form_tuple() from values already turned into datums."""
    data, bitmap, infomask, _ = fill_tuple(datums, desc)
    hoff = maxalign(SIZEOF_HEAP_TUPLE_HEADER + len(bitmap or b""))
    tup = bytearray(hoff + len(data))
    TUPLE_HEADER.pack_into(tup, 0, xmin, 0, cid, 0, 0, 0,
                           len(datums) & HEAP_NATTS_MASK,
                           infomask | HEAP_XMAX_INVALID, hoff)
    if bitmap:
        tup[SIZEOF_HEAP_TUPLE_HEADER:SIZEOF_HEAP_TUPLE_HEADER + len(bitmap)] = bitmap
    tup[hoff:] = data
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


def deform_tuple(tup, desc, detoast=None):
    """The column values of a stored tuple, decoded. A compressed or
    out-of-line value goes through detoast(datum), which returns its
    uncompressed bytes; without one it is left as a Toasted placeholder."""
    desc = make_desc(desc)
    values = []
    for att, datum in zip(desc, deform_datums(tup, desc)):
        if datum is not None and att.type.len == -1:
            if varatt.is_external(datum) or varatt.is_4b_c(datum):
                if detoast is None:
                    values.append(Toasted(bytes(datum)))
                    continue
                datum = varatt.make_4b(detoast(datum))
            datum = varatt.vardata_any(datum)
        values.append(None if datum is None else att.type.decode(datum))
    return values


class Toasted(bytes):
    """A compressed or out-of-line value read without its TOAST relation."""

    def __repr__(self):
        if varatt.is_external(self):
            rawsize, extinfo, valueid, relid = varatt.toast_pointer(self)
            return (f"<TOAST pointer: value {valueid} in relation {relid},"
                    f" {rawsize - varatt.VARHDRSZ} bytes>")
        rawsize, method, _ = varatt.compressed_parts(self)
        return f"<compressed ({'pglz' if method == 0 else 'lz4'}), {rawsize} bytes>"


def deform_datums(tup, desc):
    """heap_deform_tuple(): each column's stored bytes, header included, or
    None for NULL.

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
            values.append(data[off:off + att.type.len])
            off += att.type.len
            continue
        if data[off] == 0:                        # a pad byte: align
            off = align(off, ALIGN[att.type.align])
        size = varatt.varsize_any(data[off:])
        values.append(data[off:off + size])
        off += size
    return values
