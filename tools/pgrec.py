"""Helpers the lesson recorders share: run psql and shell commands against a
PostgreSQL 19 server and save their output verbatim.

The connection comes from the usual PGHOST, PGPORT, PGUSER and PGDATABASE.
Every psql call is a new connection, so a new backend: anything a backend
caches between statements (such as the page it last inserted into) starts
empty on each call.
"""

import os
import re
import subprocess
import sys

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


class Session:
    """A script for one psql session: shown steps echo their query and print
    psql's table; data steps print one line of JSON or text. Every step is
    preceded by a marker, so the output can be cut back into steps."""

    def __init__(self):
        self.lines = ["\\set ON_ERROR_STOP 1"]
        self.names = []

    def step(self, name, sql, shown=True):
        self.names.append(name)
        self.lines.append(f"\\echo @@{name}")
        if shown:
            self.lines += ["\\pset format aligned", "\\pset tuples_only off",
                           "\\set ECHO queries", sql, "\\set ECHO none"]
        else:
            self.lines += ["\\pset format unaligned", "\\pset tuples_only on", sql]

    def run(self):
        script = "\n".join(self.lines + ["\\echo @@end"]) + "\n"
        run = subprocess.run(["psql", "-X", "-q"], input=script, capture_output=True, text=True)
        if run.returncode != 0:
            sys.exit(f"psql failed:\n{run.stdout[-2000:]}\n{run.stderr}")
        out = run.stdout
        parts = re.split(r"^@@(\S+)\n", out, flags=re.M)
        got = dict(zip(parts[1::2], parts[2::2]))
        assert list(got) == self.names + ["end"], list(got)
        return got


def tables(text):
    """The result tables in psql's aligned output, in order: each a list of
    rows, each row a dict from column name to the value as text."""
    lines, out = text.splitlines(), []
    for i, line in enumerate(lines):
        if i and line.startswith("-") and set(line) <= set("-+"):
            names = [c.strip() for c in lines[i - 1].split("|")]
            rows, j = [], i + 1
            while j < len(lines) and not lines[j].startswith("("):
                rows.append(dict(zip(names, (c.strip() for c in lines[j].split("|")))))
                j += 1
            out.append(rows)
    return out


class Cluster:
    """A throwaway PostgreSQL cluster of the recorder's own, for lessons
    that crash the server or need a history nobody else writes to:
    initdb in DIR/data with data checksums, C locale and UTF8, started on
    PORT with its socket in DIR and no TCP. settings are passed to the
    postmaster with -c. Its log is DIR/server.log, with an empty
    log_line_prefix so that its lines carry no time or process ID.

    use() points PGHOST, PGPORT, PGUSER and PGDATABASE at it, so that
    psql() and value() talk to it."""

    def __init__(self, workdir, port, settings=None, bindir=None):
        self.dir = os.path.abspath(workdir)
        self.data = os.path.join(self.dir, "data")
        self.log = os.path.join(self.dir, "server.log")
        self.port = port
        self.bin = bindir or ""
        self.settings = {"listen_addresses": "", "log_line_prefix": "",
                         "unix_socket_directories": self.dir, **(settings or {})}

    def tool(self, name):
        return os.path.join(self.bin, name) if self.bin else name

    def initdb(self):
        import shutil
        if os.path.exists(self.dir):
            shutil.rmtree(self.dir)
        os.makedirs(self.dir)
        subprocess.run([self.tool("initdb"), "-D", self.data, "-U", "postgres", "--locale=C",
                        "-E", "UTF8", "--data-checksums"], check=True, capture_output=True)

    def options(self, data=None, port=None, socket=None):
        s = dict(self.settings, port=str(port or self.port))
        if socket:
            s["unix_socket_directories"] = socket
        return " ".join(f"-c {k}='{v}'" for k, v in s.items())

    def log_size(self):
        return os.path.getsize(self.log) if os.path.exists(self.log) else 0

    def log_since(self, offset, path=None):
        with open(path or self.log) as f:
            f.seek(offset)
            return f.read()

    def start(self, data=None, port=None, log=None, socket=None, check=True):
        """pg_ctl start -w; returns pg_ctl's exit status."""
        run = subprocess.run([self.tool("pg_ctl"), "-D", data or self.data, "-l", log or self.log,
                              "-o", self.options(port=port, socket=socket), "-w", "start"],
                             capture_output=True, text=True)
        if check and run.returncode != 0:
            sys.exit(f"pg_ctl start failed:\n{run.stdout}{run.stderr}")
        return run.returncode

    def stop(self, mode="fast", data=None):
        """pg_ctl stop; returns what it printed, as a shell record would."""
        cmd = f"pg_ctl -D . stop -m {mode}"
        run = subprocess.run([self.tool("pg_ctl"), "-D", data or self.data, "stop", "-m", mode],
                             capture_output=True, text=True, check=True)
        return f"$ {cmd}\n{run.stdout}"

    def use(self, database="postgres"):
        os.environ.update(PGHOST=self.dir, PGPORT=str(self.port), PGUSER="postgres",
                          PGDATABASE=database)


class Live:
    """One psql session kept open, for recordings where several sessions
    take turns (lessons 11 to 13). run() sends a statement and waits for
    psql to finish printing what it answered; the record is the statement,
    each line after a prompt with the session's name (as psql would show
    "A=>" at a terminal), then psql's output verbatim. The session's
    application_name is its name, so pg_stat_activity can tell them apart.

    Only send what can't block: a statement that waits for a lock would
    leave run() waiting too."""

    def __init__(self, name, log=None):
        self.name = name
        self.log = log
        self.proc = subprocess.Popen(["psql", "-X", "-v", "ON_ERROR_STOP=0"],
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                                     stderr=subprocess.STDOUT, text=True, bufsize=1,
                                     env={**os.environ, "PGAPPNAME": name})

    def run(self, sql, shown=True):
        """sql's output as psql printed it; with shown, also appended to
        self.log (a list) with the prompt lines in front."""
        self.proc.stdin.write(sql.rstrip("\n") + "\n\\echo @@done\n")
        self.proc.stdin.flush()
        out = []
        while True:
            line = self.proc.stdout.readline()
            if line == "@@done\n" or line == "":
                break
            out.append(line)
        text = "".join(out)
        if shown and self.log is not None:
            lines = sql.rstrip("\n").split("\n")
            self.log.append("".join(f"{self.name}{'=>' if i == 0 else '->'} {l}\n"
                                    for i, l in enumerate(lines)) + text)
        return text

    def close(self):
        self.proc.stdin.close()
        self.proc.wait()
