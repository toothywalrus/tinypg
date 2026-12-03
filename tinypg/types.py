"""Data types: how each one is stored inside a tuple.

Each type carries the four pg_type columns that decide its layout:
typlen (bytes, or -1 for a variable-length "varlena" value), typbyval,
typalign (c, s, i, d: 1, 2, 4 or 8 bytes) and typstorage (p plain,
x extended, e external, m main). The numbers are PostgreSQL 19's, from
SELECT typname, typlen, typbyval, typalign, typstorage FROM pg_type.

encode turns a Python value into the bytes PostgreSQL stores (for a
varlena, the bytes after the length header); decode is the reverse.
"""

import datetime
import struct
import uuid
from typing import Callable, NamedTuple

ALIGN = {"c": 1, "s": 2, "i": 4, "d": 8}

# date and timestamp count from 2000-01-01, not from 1970 (POSTGRES_EPOCH_JDATE)
EPOCH_DATE = datetime.date(2000, 1, 1)
EPOCH_TS = datetime.datetime(2000, 1, 1)


class Type(NamedTuple):
    name: str
    len: int          # typlen: bytes, or -1 for varlena
    byval: bool       # typbyval
    align: str        # typalign: c, s, i or d
    storage: str      # typstorage: p, x, e or m
    encode: Callable
    decode: Callable


def _fixed(fmt):
    s = struct.Struct("<" + fmt)
    return (lambda v: s.pack(v)), (lambda b: s.unpack(b)[0])


def _date_encode(v):
    return struct.pack("<i", (v - EPOCH_DATE).days)


def _date_decode(b):
    return EPOCH_DATE + datetime.timedelta(days=struct.unpack("<i", b)[0])


def _ts_encode(v):
    d = v - EPOCH_TS
    return struct.pack("<q", (d.days * 86400 + d.seconds) * 1_000_000 + d.microseconds)


def _ts_decode(b):
    return EPOCH_TS + datetime.timedelta(microseconds=struct.unpack("<q", b)[0])


TYPES = {t.name: t for t in [
    Type("bool", 1, True, "c", "p", lambda v: bytes([1 if v else 0]), lambda b: b[0] != 0),
    Type("int2", 2, True, "s", "p", *_fixed("h")),
    Type("int4", 4, True, "i", "p", *_fixed("i")),
    Type("int8", 8, True, "d", "p", *_fixed("q")),
    Type("float4", 4, True, "i", "p", *_fixed("f")),
    Type("float8", 8, True, "d", "p", *_fixed("d")),
    Type("oid", 4, True, "i", "p", *_fixed("I")),
    Type("date", 4, True, "i", "p", _date_encode, _date_decode),
    Type("timestamp", 8, True, "d", "p", _ts_encode, _ts_decode),
    Type("uuid", 16, False, "c", "p", lambda v: v.bytes, lambda b: uuid.UUID(bytes=bytes(b))),
    Type("text", -1, False, "i", "x", lambda v: v.encode("utf-8"), lambda b: bytes(b).decode("utf-8")),
    Type("varchar", -1, False, "i", "x", lambda v: v.encode("utf-8"), lambda b: bytes(b).decode("utf-8")),
    Type("bytea", -1, False, "i", "x", bytes, bytes),
]}

ALIASES = {"int": "int4", "integer": "int4", "smallint": "int2", "bigint": "int8",
           "real": "float4", "double precision": "float8", "boolean": "bool"}


def lookup(name):
    return TYPES[ALIASES.get(name, name)]


def coerce(typ, v):
    """A value as JSON or a command line gives it, as the Python type encode takes."""
    if v is None:
        return None
    t = lookup(typ).name
    if t == "date" and isinstance(v, str):
        return datetime.date.fromisoformat(v)
    if t == "timestamp" and isinstance(v, str):
        return datetime.datetime.fromisoformat(v)
    if t == "uuid" and isinstance(v, str):
        return uuid.UUID(v)
    if t == "bytea" and isinstance(v, str):
        return bytes.fromhex(v.removeprefix("\\x"))
    if t in ("float4", "float8"):
        return float(v)
    return v


def literal(v):
    """A value written the way psql would print it, for inspect and trace."""
    if v is None:
        return "NULL"
    if isinstance(v, bool):
        return "true" if v else "false"
    if isinstance(v, (int, float)):
        return repr(v)
    if isinstance(v, bytes):
        return "'\\x" + v.hex() + "'"
    if isinstance(v, datetime.datetime):
        s = v.isoformat(" ")
        if v.microsecond:                  # psql drops trailing zeros: .789
            s = s.rstrip("0")
        return "'" + s + "'"
    return "'" + str(v) + "'"
