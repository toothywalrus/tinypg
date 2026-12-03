"""TOAST: values too big to keep inline (heaptoast.c, toast_helper.c,
toast_internals.c, toast_compression.c, detoast.c).

When a new tuple is longer than TOAST_TUPLE_THRESHOLD (2032 bytes with
8 KB pages), heap_toast_insert_or_update() shrinks it below
TOAST_TUPLE_TARGET, largest value first: compress it inline, and if that is
not enough, move it out of line into the table's TOAST relation, cut into
chunks of at most TOAST_MAX_CHUNK_SIZE bytes, leaving an 18-byte TOAST
pointer in the tuple.

What tinypg leaves out: the TOAST relation's index on (chunk_id,
chunk_seq), so reading a value scans the TOAST heap; choosing value OIDs
(GetNewOidWithIndex), which the caller does; UPDATE; and LZ4 compression
(lz4.py only decompresses), so tinypg's default compression is pglz.
"""

from . import lz4, pglz, varatt
from .heaptuple import (SIZEOF_HEAP_TUPLE_HEADER, deform_datums, fill_tuple,
                        form_tuple_datums, make_desc)
from .page import BLCKSZ, SIZE_OF_ITEM_ID, SIZE_OF_PAGE_HEADER, maxalign


def maximum_bytes_per_tuple(tuples_per_page):
    """MaximumBytesPerTuple(): the largest tuple that fits N times on a page."""
    space = BLCKSZ - maxalign(SIZE_OF_PAGE_HEADER + tuples_per_page * SIZE_OF_ITEM_ID)
    return (space // tuples_per_page) & ~7                     # MAXALIGN_DOWN


TOAST_TUPLE_THRESHOLD = maximum_bytes_per_tuple(4)             # 2032
TOAST_TUPLE_TARGET = TOAST_TUPLE_THRESHOLD                     # 2032
TOAST_TUPLE_TARGET_MAIN = maximum_bytes_per_tuple(1)           # 8160
TOAST_MAX_CHUNK_SIZE = (maximum_bytes_per_tuple(4) - maxalign(SIZEOF_HEAP_TUPLE_HEADER)
                        - 4 - 4 - varatt.VARHDRSZ)             # 1996

# toasting.c makes the TOAST relation's columns PLAIN: its chunks are never
# packed, compressed or toasted again.
TOAST_DESC = make_desc([{"name": "chunk_id", "type": "oid", "storage": "p"},
                        {"name": "chunk_seq", "type": "int4", "storage": "p"},
                        {"name": "chunk_data", "type": "bytea", "storage": "p"}])

# default_toast_compression is lz4 in PostgreSQL 19 built with LZ4; tinypg
# cannot compress LZ4, so its default is pglz.
DEFAULT_COMPRESSION = "p"


def toast_compress_datum(datum, cmethod):
    """toast_compress_datum(): an inline compressed datum, or None when the
    data is too short or compressing saves 2 bytes or less."""
    data = bytes(varatt.vardata_any(datum))
    valsize = len(data)
    if (cmethod or DEFAULT_COMPRESSION) != "p":
        raise NotImplementedError("tinypg compresses with pglz only")
    if valsize < pglz.PGLZ_STRATEGY_DEFAULT.min_input_size:   # pglz_compress_datum()
        return None
    compressed = pglz.compress(data)
    if compressed is None:
        return None
    tmp = varatt.make_compressed(compressed, valsize, varatt.TOAST_PGLZ_COMPRESSION_ID)
    if len(tmp) < valsize - 2:                                 # VARSIZE(tmp) < valsize - 2
        return tmp
    return None


class ToastRel:
    """A table's TOAST relation: a heap of (chunk_id, chunk_seq, chunk_data)."""

    def __init__(self, heap, relid, new_oid):
        self.heap = heap          # a HeapFile with TOAST_DESC's columns
        self.relid = relid        # its OID, which every TOAST pointer names
        self.new_oid = new_oid    # called for each value's chunk_id

    def save_datum(self, datum, xid, cid=0):
        """toast_save_datum(): store the value's bytes as chunks, return the
        TOAST pointer that replaces it in the tuple."""
        if varatt.is_short(datum):
            data = bytes(varatt.vardata_any(datum))
            rawsize, extinfo = len(data) + varatt.VARHDRSZ, len(data)   # as if not short
        elif varatt.is_4b_c(datum):
            data = bytes(datum[varatt.VARHDRSZ:varatt.varsize_4b(datum)])  # va_tcinfo too
            size, method, _ = varatt.compressed_parts(datum)
            rawsize = size + varatt.VARHDRSZ
            extinfo = len(data) | method << varatt.VARLENA_EXTSIZE_BITS
        else:
            data = bytes(varatt.vardata_any(datum))
            rawsize, extinfo = len(data) + varatt.VARHDRSZ, len(data)
        valueid = self.new_oid()
        for seq, at in enumerate(range(0, len(data), TOAST_MAX_CHUNK_SIZE)):
            chunk = data[at:at + TOAST_MAX_CHUNK_SIZE]
            tup = form_tuple_datums([valueid.to_bytes(4, "little"), seq.to_bytes(4, "little"),
                                     varatt.make_4b(chunk)], TOAST_DESC, xmin=xid, cid=cid)
            self.heap.put_tuple(tup, xid)
        return varatt.make_toast_pointer(rawsize, extinfo, valueid, self.relid)

    def fetch(self, valueid):
        """toast_fetch_datum(), by a scan instead of the index: the stored
        bytes of one value, its chunks in chunk_seq order."""
        chunks = []
        for _, _, (cid, seq, data) in self.heap.scan_datums():
            if int.from_bytes(cid, "little") == valueid:
                chunks.append((int.from_bytes(seq, "little"), bytes(varatt.vardata_any(data))))
        return b"".join(c for _, c in sorted(chunks))


def decompress(stored, rawsize, method):
    if method == varatt.TOAST_PGLZ_COMPRESSION_ID:
        return pglz.decompress(stored, rawsize)
    return lz4.decompress(stored, rawsize)


def detoast(datum, toastrel=None):
    """detoast_attr(): the uncompressed bytes of any stored varlena."""
    if varatt.is_external(datum):
        if toastrel is None:
            raise ValueError("an out-of-line value needs its TOAST relation")
        rawsize, extinfo, valueid, _ = varatt.toast_pointer(datum)
        stored = toastrel.fetch(valueid)
        if (extinfo & varatt.VARLENA_EXTSIZE_MASK) < rawsize - varatt.VARHDRSZ:
            # VARATT_EXTERNAL_IS_COMPRESSED: the chunks hold va_tcinfo and the
            # compressed bytes
            datum = varatt.make_4b(stored)
            datum = bytes([datum[0] | 0x02]) + datum[1:]       # SET_VARSIZE_COMPRESSED
        else:
            return stored
    if varatt.is_4b_c(datum):
        rawsize, method, stored = varatt.compressed_parts(datum)
        return decompress(stored, rawsize, method)
    return bytes(varatt.vardata_any(datum))


def toast_insert(tup, desc, toastrel, xid, cid=0, trace=None):
    """heap_toast_insert_or_update() for an INSERT: a tuple short enough to
    store. Each step is reported to trace(event, attnum, datums, data size,
    data size limit), if given.
    """
    datums = [None if d is None else bytes(d) for d in deform_datums(tup, desc)]
    ignore, incompressible = set(), set()
    for i, (d, att) in enumerate(zip(datums, desc)):          # toast_tuple_init()
        if d is None or att.type.len != -1 or att.storage == "p":
            ignore.add(i)
    changed = False
    has_nulls = any(d is None for d in datums)
    hoff = maxalign(SIZEOF_HEAP_TUPLE_HEADER + ((len(desc) + 7) // 8 if has_nulls else 0))

    def data_size():                                          # heap_compute_data_size()
        return len(fill_tuple(datums, desc)[0])

    def biggest(for_compression, check_main):
        """toast_tuple_find_biggest_attribute()"""
        best, best_size = -1, maxalign(varatt.TOAST_POINTER_SIZE)
        for i, (d, att) in enumerate(zip(datums, desc)):
            if i in ignore or varatt.is_external(d):
                continue
            if for_compression and (i in incompressible or varatt.is_4b_c(d)):
                continue
            if check_main and att.storage != "m":
                continue
            if not check_main and att.storage not in ("x", "e"):
                continue
            if varatt.varsize_any(d) > best_size:
                best, best_size = i, varatt.varsize_any(d)
        return best

    def try_compression(i):                                   # toast_tuple_try_compression()
        nonlocal changed
        new = toast_compress_datum(datums[i], desc[i].compression)
        if new is None:
            incompressible.add(i)
            report("incompressible", i)
        else:
            datums[i], changed = new, True
            report("compressed", i)

    def externalize(i, event):                                # toast_tuple_externalize()
        nonlocal changed
        ignore.add(i)
        datums[i], changed = toastrel.save_datum(datums[i], xid, cid), True
        report(event, i)

    def report(event, i):
        if trace:
            trace(event, i, datums, data_size(), max_data)

    max_data = TOAST_TUPLE_TARGET - hoff
    report("start", None)
    # 1: compress EXTENDED values, biggest first; one still bigger than the
    #    target on its own goes out of line at once
    while data_size() > max_data:
        i = biggest(True, False)
        if i < 0:
            break
        if desc[i].storage == "x":
            try_compression(i)
        else:
            incompressible.add(i)
        if varatt.varsize_any(datums[i]) > max_data and toastrel is not None:
            externalize(i, "external-at-once")
    # 2: move EXTENDED and EXTERNAL values out of line, biggest first
    while data_size() > max_data and toastrel is not None:
        i = biggest(False, False)
        if i < 0:
            break
        externalize(i, "external")
    # 3: compress MAIN values
    while data_size() > max_data:
        i = biggest(True, True)
        if i < 0:
            break
        try_compression(i)
    # 4: MAIN values out of line, only if the tuple cannot fit a page at all
    max_data = TOAST_TUPLE_TARGET_MAIN - hoff
    while data_size() > max_data and toastrel is not None:
        i = biggest(False, True)
        if i < 0:
            break
        externalize(i, "external-main")
    if not changed:
        return tup
    return form_tuple_datums(datums, desc, xmin=xid, cid=cid)
