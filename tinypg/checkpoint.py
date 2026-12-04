"""Checkpoints (CreateCheckPoint() in src/backend/access/transam/xlog.c,
CheckPoint in src/include/catalog/pg_control.h).

An online checkpoint, in 19:
1. logs an XLOG_CHECKPOINT_REDO record; where it starts is the new redo
   point, and from then on the first change to each page logs the page
   whole (RedoRecPtr);
2. writes every buffer that was dirty when it began (BufferSync());
3. logs the running transactions, for standbys (LogStandbySnapshot());
4. logs XLOG_CHECKPOINT_ONLINE, holding a CheckPoint: the redo point and
   counters recovery starts from (next xid, next OID, ...), and flushes;
5. records it in the control file, global/pg_control.
After a crash, replay starts at the redo point of the last completed
checkpoint: everything before it is in the data files.

tinypg keeps its control data as a dict (lesson 8 reads it); the server's
pg_control has many more fields.
"""

import struct
from typing import NamedTuple

from .wal import (RM_XLOG_ID, XLOG_CHECKPOINT_ONLINE, XLOG_CHECKPOINT_REDO, assemble)

WAL_LEVEL_REPLICA = 1

# CheckPoint, with C's alignment on a 64-bit machine: 96 bytes
CHECKPOINT = struct.Struct("<QII?3xi?7xQIIQIIIIqIII4x")
XL_CHECKPOINT_REDO = struct.Struct("<i")          # wal_level


class CheckPoint(NamedTuple):
    redo: int
    this_tli: int
    prev_tli: int
    full_page_writes: bool
    wal_level: int
    logical_decoding: bool
    next_xid: int             # FullTransactionId: epoch << 32 | xid
    next_oid: int
    next_multi: int
    next_multi_offset: int
    oldest_xid: int
    oldest_xid_db: int
    oldest_multi: int
    oldest_multi_db: int
    time: int                 # pg_time_t: seconds since 1970
    oldest_commit_ts_xid: int
    newest_commit_ts_xid: int
    oldest_active_xid: int

    def pack(self):
        return CHECKPOINT.pack(*self)

    @classmethod
    def unpack(cls, data):
        return cls(*CHECKPOINT.unpack(data))


def create_checkpoint(pool, wal, backend, counters, others=()):
    """An online checkpoint. counters is a CheckPoint whose redo field is
    ignored: the values tinypg can't know (next xid, OIDs, the time...).
    others are records other processes logged after the redo point, as
    finished bytes, placed before the checkpoint record as the server
    placed them. Returns (redo, checkpoint start, checkpoint end, tags written)."""
    redo, _ = wal.insert(assemble(RM_XLOG_ID, XLOG_CHECKPOINT_REDO, 0,
                                  main=XL_CHECKPOINT_REDO.pack(counters.wal_level)))
    wal.redo_lsn = redo
    written = pool.buffer_sync(backend)
    for rec in others:
        wal.insert_raw(bytearray(rec))
    cp = counters._replace(redo=redo)
    start, end = wal.insert(assemble(RM_XLOG_ID, XLOG_CHECKPOINT_ONLINE, 0, main=cp.pack()))
    wal.flush(end)
    wal.control = {"checkPoint": start, "redo": redo, "checkPointCopy": cp}
    return redo, start, end, written
