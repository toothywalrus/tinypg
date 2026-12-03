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
```

`inspect` reads any heap file whose column types tinypg knows (`bool`,
`int2`, `int4`, `int8`, `float4`, `float8`, `oid`, `date`, `timestamp`,
`uuid`, `text`, `varchar`, `bytea`), including a real PostgreSQL table file
(`SELECT pg_relation_filepath('t')`, after a `CHECKPOINT`).

## Layout

- `tinypg/page.py`: the 8 KB page (`bufpage.h`, `bufpage.c`)
- `tinypg/types.py`: data types and how each is stored (`pg_type`)
- `tinypg/varatt.py`: varlena length headers (`varatt.h`)
- `tinypg/heaptuple.py`: heap tuples (`htup_details.h`, `heaptuple.c`)
- `tinypg/heapfile.py`: a table as a file of pages (`heapam.c`, `hio.c`)
- `tinypg/cli.py`: `inspect`, `trace`, `compare`
- `tools/record_pg19.py`: records lesson 1's fixture (and the lesson's
  outputs) from a running PostgreSQL 19 server with `pageinspect`
- `tools/record_tuple_layout.py`: the same for lesson 2
- `tools/pgrec.py`: what the recorders share
