"""Helpers the lesson recorders share: run psql and shell commands against a
PostgreSQL 19 server and save their output verbatim.

The connection comes from the usual PGHOST, PGPORT, PGUSER and PGDATABASE.
Every psql call is a new connection, so a new backend: anything a backend
caches between statements (such as the page it last inserted into) starts
empty on each call.
"""

import os
import subprocess

REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def psql(sql, echo=True, aligned=False):
    """Run sql through psql; with echo, the output shows each query as sent.
    Neither: unaligned values only. aligned: psql's table, no query."""
    flags = ["-e"] if echo else [] if aligned else ["-At"]
    cmd = ["psql", "-X", "-v", "ON_ERROR_STOP=1"] + flags
    return subprocess.run(cmd, input=sql, capture_output=True, text=True,
                          check=True).stdout


def value(sql):
    """The single value a query returns, as text."""
    return psql(sql, echo=False).strip()


def shell(command, cwd, env=None):
    """Run a shell command; the record starts with the command line itself."""
    out = subprocess.run(command, shell=True, cwd=cwd, capture_output=True,
                         text=True, check=True, env={**os.environ, **(env or {})})
    return f"$ {command}\n{out.stdout}"


def raw_pages(rel, fork="main"):
    """Every page of a relation fork, as hex, copied from shared buffers."""
    n = int(value(f"SELECT pg_relation_size('{rel}', '{fork}') / 8192;"))
    return [value(f"SELECT encode(get_raw_page('{rel}', '{fork}', {b}), 'hex');")
            for b in range(n)]


def columns(rel):
    """The table's columns as tinypg describes them: name, type, attstorage
    and attcompression (empty for the default)."""
    rows = value(f"SELECT attname, typname, attstorage, attcompression FROM pg_attribute "
                 f"JOIN pg_type ON pg_type.oid = atttypid "
                 f"WHERE attrelid = '{rel}'::regclass AND attnum > 0 "
                 f"ORDER BY attnum;")
    return [dict(zip(("name", "type", "storage", "compression"), r.split("|")))
            for r in rows.splitlines()]


class Out:
    """The directory a recorder writes its NN-name.txt files to."""

    def __init__(self, path):
        self.path = path
        os.makedirs(path, exist_ok=True)

    def save(self, name, text):
        with open(os.path.join(self.path, name), "w") as f:
            f.write(text)
        return text
