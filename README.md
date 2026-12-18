# tinypg

A tiny PostgreSQL in Python, written alongside the course
[PostgreSQL internals, by building tinypg](https://blog.toothywalrus.dev/lib/postgres-internals/).
Each lesson explains how PostgreSQL 19.0 implements something, reading its
source, and then adds a simplified version of it here.

tinypg is for reading, not for storing data. It is single-process, has no
SQL yet, and leaves out whatever a lesson has not reached. Where it does
implement something, it follows PostgreSQL's on-disk layout: the tests
compare its pages with pages recorded from a real PostgreSQL 19.0 server.

## Lessons are tags

The code as it stands at the end of lesson N is the tag `lesson-NN`:

| tag | lesson | what it adds |
|---|---|---|
| `lesson-01` | A table is a file of 8 KB pages | heap pages, line pointers, heap tuple headers, a table file |
| `lesson-02` | Inside a tuple: alignment, nulls and varlena | data types with pg_type's length and alignment, the null bitmap, 1-byte and 4-byte varlena headers |
| `lesson-03` | TOAST: values too big for a page | pglz compression, compressed and external varlenas, a TOAST relation of chunks, the toaster's rounds; LZ4 decompression |
| `lesson-04` | The free space map | the `_fsm` fork as a tree of pages of binary trees, categories, `fp_next_slot`, choosing a page for an INSERT, reusing unused line pointers |
| `lesson-05` | Shared buffers: a page cache with pins and locks | a buffer pool: descriptors with PostgreSQL 19's 64-bit state word, the buffer table, pins and usage counts, content locks, clock-sweep eviction; tables read and written through it |
| `lesson-06` | The write-ahead log | WAL records built as `XLogRecordAssemble()` builds them, CRC-32C, LSNs, WAL pages and records running on across them, heap insert and commit records, `pd_lsn`, and the log flushed before a page is written |
| `lesson-07` | Checkpoints, full-page writes and checksums | `pg_checksum_page()`, full-page images with their hole, `FPI_FOR_HINT` when a hint bit dirties a page, and an online checkpoint: the redo record, `BufferSync()`, the checkpoint record |
| `lesson-08` | Crash recovery: replaying the log | reading `pg_control`, reading the log forward from the redo point until a record isn't valid, restoring page images, applying a record only when it ends past the page's `pd_lsn`, heap insert redo, checksums verified when a page is read |
| `lesson-09` | Transaction IDs and the commit log | lazy xid assignment, parents before subtransactions, the next-xid counter and its wraparound, `pg_xact` pages and segment files (two bits per xid), commit and abort with subtransactions, sub-committed across pages, ZEROPAGE for a new page, redo of commit, abort and ZEROPAGE records |
| `lesson-10` | xmin, xmax and the life of a row version | UPDATE and DELETE on a page: the new version's header, t_xmax and t_ctid on the old one, HOT and heap-only flags, HEAP_KEYS_UPDATED, pd_prune_xid, following t_ctid to the newest version |
| `lesson-11` | Snapshots: what a transaction can see | snapshots from the proc array (xmin, xmax, the running xids, cached subtransaction xids and their overflow), `XidInMVCCSnapshot()`, pg_subtrans, a snapshot per statement in READ COMMITTED and one per transaction in REPEATABLE READ, the xmin a backend holds between statements |
| `lesson-12` | Visibility rules and hint bits | `HeapTupleSatisfiesMVCC()` branch by branch (inserter, deleter, the transaction's own changes by command id), hint bits and when a reader may set them (the snapshot, the commit log's per-group LSN for asynchronous commits), a sequential scan's page-at-a-time check that marks the buffer dirty once, and the full-page image a hint can cost after a checkpoint |
| `lesson-13` | HOT updates and page pruning | `heap_page_prune_opt()` on a read: `pd_prune_xid`, the backend's own horizon (`GlobalVisTestIsRemovableXid()`, recomputed only when its snapshot's xmin moved), the 10% free-space trigger; `HeapTupleSatisfiesVacuumHorizon()`; HOT chains walked from their roots into redirects, LP_DEAD and LP_UNUSED line pointers; `PageRepairFragmentation()` byte for byte; `heap_hot_search_buffer()` |
| `lesson-14` | VACUUM: removing dead tuples | `heap_vacuum_rel()`'s three phases on one page: the first heap pass pruning with VACUUM's OldestXmin and collecting LP_DEAD line pointers, the index pass deleting the entries that point at them, the second heap pass marking them LP_UNUSED and `PageTruncateLinePointerArray()`; dead line pointers made unused at once on a table without indexes; tuples dead but not yet removable; the all-visible decision; bypassing the index pass below 2% of pages |
| `lesson-15` | The visibility map | the `_vm` fork's page layout (two bits per heap page, four heap pages to a byte), setting and clearing bits as the WAL records of prunes and deletes say, byte for byte against the server's map page; `VACUUM`'s page skipping (`SKIP_PAGES_THRESHOLD`, the last page, aggressive vacuums and all-frozen pages); an index-only scan's heap fetches |
| `lesson-16` | Freezing and transaction ID wraparound | xids on the 2^32 circle (`age()`, `SetTransactionIdLimit()`'s limits), `VACUUM`'s freeze cutoffs, freeze plans for each tuple and the page-level decision (required before `FreezeLimit`, opportunistic when a full page image is written anyway), freezing a lock-only multixact out of `xmax`, all byte for byte against the server's pages; what a snapshot sees after `pg_resetwal` moves the next xid by 2^31 |
| `lesson-17` | B-tree pages and the Lehman–Yao tree | B-tree index pages: index and pivot tuples, the special space and the metapage, `CREATE INDEX`'s bottom-up build with suffix-truncated high keys, byte for byte against the server's pages; `_bt_search()` with `_bt_binsrch()`, `_bt_compare()`'s minus infinity, and `_bt_moveright()` along right links |
| `lesson-18` | B-tree insertion and page splits | Inserting one tuple at a time: the first root, `_bt_findsplitloc()`'s choice of split point (with PostgreSQL's own `pg_qsort()`), `_bt_split()`'s two halves, the parent's new downlink and new roots; 149,411 inserts replayed to the server's pages and B-tree WAL records |
| `lesson-19` | Deduplication and bottom-up deletion | Making room on a full leaf before splitting it: posting list tuples and `_bt_dedup_pass()` (with the single-value strategy), posting list splits, and bottom-up deletion with the heap's side of it (which blocks it reads, and when it stops); replayed to the server's pages and WAL records, deleted offsets and all |
| `lesson-20` | Hash indexes | `hashint4()`, the metapage, bucket, overflow and bitmap pages, the arithmetic from a bucket to its block, and inserts with overflow pages, bucket splits, the cleanup after them and the squeeze that frees overflow pages; replayed to the server's pages and WAL records; searching |
| `lesson-21` | GIN and GiST, briefly | reading both: GIN's entry tree, posting lists packed and unpacked with varbyte encoding, posting trees, the pending list, searches for all of or one of several keys; GiST's boxes for points, a search in a box, the nearest rows by best-first search, choosing a leaf by least enlargement; checked against the server's pages and answers |
| `lesson-22` | From text to parse tree | a scanner with the server's 499 keywords, and a parser by precedence climbing for a part of SELECT, writing the raw parse tree as the server's `nodeToString()` does; compared with the server's trees and syntax errors on 2,894 random statements |

```sh
git checkout lesson-01
```

A fix to an earlier lesson's code gets a new tag (`lesson-01.1`); tags are
never moved.

## Running it

Python 3.15, standard library only.

```sh
python3 -m unittest                                   # the tests
python3 -m tinypg compare tests/fixtures/pg19_fruit.json
python3 -m tinypg trace tests/fixtures/pg19_fruit.json
python3 -m tinypg inspect path/to/table/file --types int,text
python3 -m tinypg compare tests/fixtures/pg19_layout.json
python3 -m tinypg trace-layout tests/fixtures/pg19_layout.json ib bi nulls:2
python3 -m tinypg compare tests/fixtures/pg19_toast.json
python3 -m tinypg trace-toast tests/fixtures/pg19_toast.json docs:8 pair:1
python3 -m tinypg inspect path/to/table/file --types int,text --toast path/to/toast/file
python3 -m tinypg compare tests/fixtures/pg19_fsm.json
python3 -m tinypg trace-fsm tests/fixtures/pg19_fsm.json
python3 -m tinypg fsm path/to/table/file_fsm
python3 -m tinypg compare tests/fixtures/pg19_buffers.json
python3 -m tinypg trace-buffers tests/fixtures/pg19_buffers.json
python3 -m tinypg compare tests/fixtures/pg19_wal.json
python3 -m tinypg waldump tests/fixtures/pg19_wal.json
python3 -m tinypg trace-wal tests/fixtures/pg19_wal.json
python3 -m tinypg compare tests/fixtures/pg19_checkpoint.json
python3 -m tinypg checksums tests/fixtures/pg19_checkpoint.json
python3 -m tinypg trace-checkpoint tests/fixtures/pg19_checkpoint.json
python3 -m tinypg recover tests/fixtures/pg19_recovery.json crash1
python3 -m tinypg recover tests/fixtures/pg19_recovery.json crash2
python3 -m tinypg trace-recovery tests/fixtures/pg19_recovery.json
python3 -m tinypg clog tests/fixtures/pg19_xact.json part1
python3 -m tinypg clog tests/fixtures/pg19_xact.json part2
python3 -m tinypg trace-xact tests/fixtures/pg19_xact.json
python3 -m tinypg versions tests/fixtures/pg19_versions.json
python3 -m tinypg trace-versions tests/fixtures/pg19_versions.json
python3 -m tinypg snapshots tests/fixtures/pg19_snapshots.json
python3 -m tinypg trace-snapshots tests/fixtures/pg19_snapshots.json
python3 -m tinypg visibility tests/fixtures/pg19_visibility.json
python3 -m tinypg pruning tests/fixtures/pg19_pruning.json
python3 -m tinypg vacuum tests/fixtures/pg19_vacuum.json
python3 -m tinypg vm tests/fixtures/pg19_vm.json
python3 -m tinypg freeze tests/fixtures/pg19_freezing.json
python3 -m tinypg btree tests/fixtures/pg19_btree_pages.json
python3 -m tinypg btinsert tests/fixtures/pg19_btree_inserts.json
python3 -m tinypg btdedup tests/fixtures/pg19_btree_dedup.json
python3 -m tinypg hash tests/fixtures/pg19_hash.json
python3 -m tinypg gin tests/fixtures/pg19_gin_gist.json
python3 -m tinypg gist tests/fixtures/pg19_gin_gist.json
python3 -m tinypg parse "SELECT a, b * 2 FROM t WHERE b > 10"
python3 -m tinypg compare-parser tests/fixtures/pg19_parser.json
```

`inspect` reads any heap file whose column types tinypg knows (`bool`,
`int2`, `int4`, `int8`, `float4`, `float8`, `oid`, `date`, `timestamp`,
`uuid`, `text`, `varchar`, `bytea`), including a real PostgreSQL table file
(`SELECT pg_relation_filepath('t')`, after a `CHECKPOINT`). With `--toast`
and the file of the table's TOAST relation, it reads out-of-line values too.

tinypg compresses with pglz only. PostgreSQL 19 built with LZ4 uses LZ4 by
default (`default_toast_compression`); tinypg reads such values but cannot
write them, so `compare` checks LZ4 tables by reading the server's pages.

## Layout

- `tinypg/page.py`: the 8 KB page (`bufpage.h`, `bufpage.c`)
- `tinypg/types.py`: data types and how each is stored (`pg_type`)
- `tinypg/varatt.py`: varlena length headers (`varatt.h`)
- `tinypg/heaptuple.py`: heap tuples (`htup_details.h`, `heaptuple.c`)
- `tinypg/heapfile.py`: a table as a file of pages (`heapam.c`, `hio.c`)
- `tinypg/pglz.py`: pglz compression (`pg_lzcompress.c`)
- `tinypg/lz4.py`: LZ4 block decompression (liblz4's format)
- `tinypg/fsm.py`: the free space map (`freespace.c`, `fsmpage.c`)
- `tinypg/bufmgr.py`: shared buffers (`buf_internals.h`, `bufmgr.c`,
  `freelist.c`, `buf_table.c`)
- `tinypg/wal.py`: the write-ahead log (`xloginsert.c`, `xlog.c`,
  `xlogrecord.h`, `xlog_internal.h`); `tinypg/crc32c.py`: its checksum
- `tinypg/checksum.py`: page checksums (`checksum_impl.h`);
  `tinypg/checkpoint.py`: online checkpoints (`CreateCheckPoint()`)
- `tinypg/recovery.py`: crash recovery (`xlogrecovery.c`, `xlogutils.c`,
  `heapam_xlog.c`)
- `tinypg/clog.py`: transaction IDs and the commit log (`varsup.c`,
  `xact.c`, `clog.c`)
- `tinypg/versions.py`: row versions, UPDATE and DELETE on a page
  (`heapam.c`)
- `tinypg/snapshot.py`: snapshots, the proc array and sessions running
  transactions at two isolation levels (`procarray.c`, `snapmgr.c`,
  `subtrans.c`)
- `tinypg/visibility.py`: which versions a snapshot sees, and hint bits
  (`heapam_visibility.c`)
- `tinypg/prune.py`: HOT chains and pruning on read, and each backend's
  horizon (`pruneheap.c`, `bufpage.c`, `procarray.c`)
- `tinypg/vacuum.py`: VACUUM's heap passes and index pass, on a list of
  pages and an index given as its entries (`vacuumlazy.c`, `vacuum.c`)
- `tinypg/vm.py`: the visibility map, and which pages `VACUUM` skips
  (`visibilitymap.c`, `vacuumlazy.c`, `nodeIndexonlyscan.c`)
- `tinypg/freeze.py`: freezing and the xid limits (`heapam.c`,
  `pruneheap.c`, `vacuum.c`, `varsup.c`)
- `tinypg/btree.py`: B-tree index pages, building and searching
  (`nbtree.h`, `itup.h`, `nbtpage.c`, `nbtsort.c`, `nbtutils.c`,
  `nbtsearch.c`)
- `tinypg/btdedup.py`: posting lists, deduplication and bottom-up
  deletion (`nbtdedup.c`, `nbtinsert.c`, `nbtpage.c`, `heapam.c`,
  `bufpage.c`)
- `tinypg/btinsert.py`: B-tree inserts and page splits (`nbtinsert.c`,
  `nbtsplitloc.c`, `sort_template.h`)
- `tinypg/toast.py`: TOAST (`heaptoast.c`, `toast_helper.c`,
  `toast_internals.c`, `toast_compression.c`, `detoast.c`)
- `tinypg/cli.py`: `inspect`, `fsm`, `trace`, `compare`, `trace-layout`,
  `trace-toast`, `trace-fsm`, `trace-buffers`, `waldump`, `trace-wal`, `checksums`, `trace-checkpoint`,
  `recover`, `trace-recovery`, `clog`, `trace-xact`, `versions`, `trace-versions`,
  `snapshots`, `trace-snapshots`, `visibility`, `pruning`, `vacuum`, `vm`, `freeze`,
  `btree`, `btinsert`, `btdedup`
- `tools/record_pg19.py`: records lesson 1's fixture (and the lesson's
  outputs) from a running PostgreSQL 19 server with `pageinspect`
- `tools/record_tuple_layout.py`: the same for lesson 2
- `tools/record_toast.py`: the same for lesson 3
- `tools/record_fsm.py`: the same for lesson 4
- `tools/record_buffers.py`: the same for lesson 5 (needs a server set up
  as its docstring says: a 16-buffer pool, autovacuum and the background
  writer's cleaning off)
- `tools/record_wal.py`: the same for lesson 6 (reads the WAL segment
  files through `pg_read_binary_file()`, so it needs a superuser)
- `tools/record_checkpoint.py`: the same for lesson 7 (runs `CHECKPOINT`
  and reads data and WAL files, so it needs a superuser too)
- `tools/record_recovery.py`: the same for lesson 8. It makes a cluster of
  its own with `initdb` in a directory you name and crashes it twice, so it
  needs PostgreSQL 19's programs, not a running server
- `tools/record_xact.py`: the same for lesson 9, also on a cluster of its
  own, whose xids nothing else takes
- `tools/record_versions.py`: the same for lesson 10, on a cluster of its
  own too
- `tools/record_snapshots.py`: the same for lesson 11, on a cluster of its
  own, with several psql sessions open at once taking turns
- `tools/record_visibility.py`: the same for lesson 12, on a cluster of its
  own with checksums on and the WAL writer slowed down, so that an
  asynchronous commit stays unflushed for a few statements
- `tools/record_pruning.py`: the same for lesson 13, on a cluster of its
  own; it saves the page around every statement and finds the prunes in
  the WAL with `pg_walinspect`
- `tools/record_vacuum.py`: the same for lesson 14, on a cluster of its
  own; it saves the page, the index's entries and the WAL around every
  VACUUM
- `tools/record_vm.py`: the same for lesson 15, on a cluster of its own;
  it saves the map's first page and the WAL records on the table and its
  map after every step
- `tools/record_freezing.py`: the same for lesson 16, on a cluster of its
  own, which it ends by moving the next xid with `pg_resetwal`; it saves
  each table's page around every `VACUUM`
- `tools/record_btree_pages.py`: the same for lesson 17, on a cluster of
  its own; it saves the index's pages after `CREATE INDEX` and after an
  insert that splits a leaf
- `tools/record_btree_inserts.py`: the same for lesson 18; it saves, for
  each insert statement, the rows' heap TIDs, the index's pages (most as
  hashes) and the B-tree WAL records `pg_waldump` lists
- `tools/record_btree_dedup.py`: the same for lesson 19; it saves each
  index's pages before its first step and, for each step, the index
  inserts its statements made (keys, heap TIDs, and for an UPDATE the
  old TIDs), the index's WAL records and its pages
- `tools/pgrec.py`: what the recorders share

## Licence

MIT, see `LICENSE`.
