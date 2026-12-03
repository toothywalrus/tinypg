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
```

`inspect` reads any heap file with `int` and `text` columns, including a
real PostgreSQL table file (`SELECT pg_relation_filepath('t')`, after a
`CHECKPOINT`).

## Layout

- `tinypg/page.py`: the 8 KB page (`bufpage.h`, `bufpage.c`)
- `tinypg/heaptuple.py`: heap tuples (`htup_details.h`, `heaptuple.c`)
- `tinypg/heapfile.py`: a table as a file of pages (`heapam.c`, `hio.c`)
- `tinypg/cli.py`: `inspect`, `trace`, `compare`
- `tools/record_pg19.py`: records the fixture (and the lesson's outputs)
  from a running PostgreSQL 19 server with `pageinspect`
