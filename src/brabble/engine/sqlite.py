"""SQLite behind the few parts of psycopg's interface the engine uses, so that each query is written once.

Queries are written for PostgreSQL. `translate` rewrites the constructs SQLite spells differently, and columns are
declared with names of ours (`timetext`, `jsontext`, ...) so that what comes back has the same Python types: times
with a zone, dicts and lists, true and false. A test runs the whole suite on both.

One connection writes at a time. A transaction takes its turn at its first write, not before, and waits for it up to
DISCOVER_DB_LOCK_TIMEOUT seconds; what it only reads never waits. That is PostgreSQL's 'read committed' as well.
"""
import hashlib
import json
import os
import re
import sqlite3
import threading
from contextlib import contextmanager
from datetime import date, datetime, time, timezone
from functools import lru_cache
from pathlib import Path

OLDEST = (3, 39)                # IS DISTINCT FROM, RETURNING and ->> are all there from this one on

RULES = [(re.compile(a), b) for a, b in (
    (r"= ANY\(%s\)", "IN (SELECT value FROM json_each(%s))"),
    (r"SELECT unnest\(%s::text\[\]\)", "SELECT value FROM json_each(%s)"),
    (r"\bblocks && %s", "id IN (SELECT entity_id FROM entity_blocks WHERE token IN (SELECT value FROM json_each(%s)))"),
    (r"([\w.]+) \?\| %s", r"has_any(\1, %s)"),
    (r"([\w.]+) \? %s", r"has_key(\1, %s)"),
    (r"(\w+) - %s(?:::text)?", r"drop_key(\1, %s)"),
    (r"starts_with\(([\w.]+), %s\)", r"instr(\1, %s) = 1"),
    (r"array_agg\((.+?)\)( FILTER \(.+?\))? AS (\w+)(?=,| FROM)", r'json_group_array(\1)\2 AS "\3 [jsontext]"'),
    (r"bool_and\((\w+)\) AS (\w+)", r'min(\1) AS "\2 [boolint]"'),
    (r"max\((\w+_at)\) AS (\w+)", r'max(\1) AS "\2 [timetext]"'),
    (r"(?<!>)(->(?:%s|'\w+')) AS (\w+)", r'\1 AS "\2 [jsontext]"'),
)]
DDL_RULES = [(re.compile(a), b) for a, b in (
    (r"bigserial PRIMARY KEY", "INTEGER PRIMARY KEY AUTOINCREMENT"),
    (r"timestamptz DEFAULT now\(\)", "timetext DEFAULT (strftime('%Y-%m-%dT%H:%M:%f000+00:00', 'now'))"),
    (r"\btimestamptz\b", "timetext"), (r"\bjsonb\b", "jsontext"), (r"\bboolean\b", "boolint"), (r"\bbytea\b", "blob"),
    (r"text\[\]( NOT NULL DEFAULT) '\{\}'", r"jsontext\1 '[]'"), (r"text\[\]", "jsontext"),
    (r"CREATE INDEX IF NOT EXISTS \w+ ON \w+ USING gin\(\w+\);", ""),
)]
# the words of each record's name, one a row: PostgreSQL has an index for looking into a list, here it is a table
BLOCKS = """
CREATE TABLE IF NOT EXISTS entity_blocks(token text, entity_id bigint, PRIMARY KEY(token, entity_id)) WITHOUT ROWID;
CREATE INDEX IF NOT EXISTS entity_blocks_entity ON entity_blocks(entity_id);
CREATE TRIGGER IF NOT EXISTS entity_blocks_change AFTER UPDATE OF blocks ON entities WHEN NEW.blocks IS NOT OLD.blocks BEGIN
  DELETE FROM entity_blocks WHERE entity_id = NEW.id;
  INSERT OR IGNORE INTO entity_blocks SELECT value, NEW.id FROM json_each(NEW.blocks);
END;
"""


@lru_cache(maxsize=512)
def translate(sql, given):
    """`given`: the query comes with values, so that %s is a place for one and %% a plain per cent sign."""
    for rx, to in RULES:
        sql = rx.sub(to, sql)
    return sql.replace("%s", "?").replace("%%", "%") if given else sql


def dumps(v):
    return json.dumps(v, sort_keys=True, ensure_ascii=False, allow_nan=False)


def put(v):
    """A Python value as it is stored. Times are UTC and of one length, so that they sort and compare as text."""
    if isinstance(v, datetime):
        return v.astimezone(timezone.utc).isoformat(timespec="microseconds")
    if isinstance(v, date):
        return put(datetime.combine(v, time(), timezone.utc))
    if isinstance(v, (list, tuple, set)):
        return dumps(list(v))
    if hasattr(v, "obj"):                     # store.J
        return dumps(v.obj)
    return v.item() if hasattr(v, "item") else v


sqlite3.register_converter("jsontext", json.loads)
sqlite3.register_converter("timetext", lambda b: datetime.fromisoformat(b.decode()))
sqlite3.register_converter("boolint", lambda b: b == b"1")


def _drop(obj, key):
    d = json.loads(obj)
    d.pop(key, None)
    return dumps(d)


def _split(s, sep, n):
    parts = s.split(sep)
    return parts[n - 1] if n <= len(parts) else ""


FUNCTIONS = (("has_key", 2, lambda o, k: o is not None and k in json.loads(o)), ("has_any", 2, lambda o, ks: o is not None and any(k in json.loads(o) for k in json.loads(ks))),
             ("drop_key", 2, _drop), ("split_part", 3, _split))


class Rows(list):
    """What a query gave, all of it read: nothing stays open that a later write would trip over."""
    rowcount = -1

    def fetchone(self):
        return self.pop(0) if self else None

    def fetchall(self):
        return list(self)


_QUEUES, _QUEUES_LOCK = {}, threading.Lock()


def _queue(path):
    """Where this program's own threads wait for their turn to write. SQLite lets waiters try again at random, and under
    load some never get in; it is left to settle only what happens between programs."""
    with _QUEUES_LOCK:
        return _QUEUES.setdefault(str(path.resolve()), threading.Semaphore())


class Connection:
    broken = False

    def __init__(self, path):
        if sqlite3.sqlite_version_info < OLDEST:
            raise RuntimeError(f"this Python comes with SQLite {sqlite3.sqlite_version}; {'.'.join(map(str, OLDEST))} or newer is needed")
        self.path, self.autocommit, self.closed = Path(path), False, False
        self._lock, self._alone = threading.RLock(), {}
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self._wait, self._queue, self._mine = float(os.environ.get("DISCOVER_DB_LOCK_TIMEOUT", "600")), _queue(self.path), False
        self._c = sqlite3.connect(self.path, timeout=self._wait, isolation_level=None,
                                  detect_types=sqlite3.PARSE_DECLTYPES | sqlite3.PARSE_COLNAMES, check_same_thread=False)
        for p in ("journal_mode=WAL", "synchronous=NORMAL", "foreign_keys=ON", "case_sensitive_like=ON"):
            self._c.execute(f"PRAGMA {p}")
        for name, n, f in FUNCTIONS:
            self._c.create_function(name, n, f, deterministic=True)

    # ---- queries ------------------------------------------------------------------------------
    def begin(self):
        """Take the turn to write, for the rest of this transaction."""
        if self._c.in_transaction:
            return
        if not self._queue.acquire(timeout=self._wait):
            raise sqlite3.OperationalError(f"{self.path.name} is busy: another save took more than {self._wait:g} seconds")
        self._mine = True
        try:
            self._c.execute("BEGIN IMMEDIATE")
        except BaseException:
            self._end()
            raise

    def _end(self):
        if self._mine:
            self._mine = False
            self._queue.release()

    def execute(self, sql, args=None):
        with self._lock:
            values, alone = [put(a) for a in args or ()], self.autocommit and not self._c.in_transaction
            writes = sql.lstrip()[:6].upper() != "SELECT"
            if writes:
                self.begin()
            try:
                cur = self._c.execute(translate(sql, args is not None), values)
                names = [d[0].split(" [")[0] for d in cur.description or ()]
                out = Rows(dict(zip(names, r)) for r in cur.fetchall()) if names else Rows()
                out.rowcount = cur.rowcount
            except BaseException:
                if writes and alone:
                    self.rollback()
                raise
            if writes and alone:
                self.commit()
            return out

    def executemany(self, sql, many):
        with self._lock:
            own = not self._c.in_transaction          # all or nothing, and one write to the disk instead of one a row
            self.begin()
            try:
                self._c.executemany(translate(sql, True), ([put(a) for a in args] for args in many))
            except BaseException:
                if own:
                    self.rollback()
                raise
            if own and self.autocommit:
                self.commit()

    @contextmanager
    def cursor(self):
        yield self

    # ---- transactions -------------------------------------------------------------------------
    @contextmanager
    def transaction(self):
        was, self.autocommit = self.autocommit, False
        try:
            yield self
            self.commit()
        except BaseException:
            self.rollback()
            raise
        finally:
            self.autocommit = was

    def commit(self):
        if self._c.in_transaction:
            self._c.commit()
        self._end()

    def rollback(self):
        if self._c.in_transaction:
            self._c.rollback()
        self._end()

    def __enter__(self):
        return self

    def __exit__(self, kind, *exc):
        try:
            self.commit() if kind is None else self.rollback()
        finally:
            self.close()

    def close(self):
        for key in list(self._alone):
            self.let_go(key)
        self._c.close()
        self._end()
        self.closed = True

    # ---- one at a time ------------------------------------------------------------------------
    def alone(self, key):
        """Hold `key`, or False when another connection does. The system lets go of it when the program dies."""
        at = self.path.with_name(f".{self.path.name}.{hashlib.sha256(key.encode()).hexdigest()[:10]}.lock")
        c = sqlite3.connect(at, timeout=0, isolation_level=None, check_same_thread=False)
        try:
            c.execute("BEGIN EXCLUSIVE")
        except sqlite3.OperationalError:
            c.close()
            return False
        self._alone[key] = c
        return True

    def let_go(self, key):
        c = self._alone.pop(key, None)
        if c:
            c.close()

    # ---- tables -------------------------------------------------------------------------------
    def create(self, ddl):
        for rx, to in DDL_RULES:
            ddl = rx.sub(to, ddl)
        self.begin()
        for one in filter(str.strip, ddl.split(";")):
            table = re.match(r"\s*ALTER TABLE (\w+) (.+)", one, re.S)
            if not table:
                self._c.execute(one)
                continue
            there = {r[1] for r in self._c.execute(f"PRAGMA table_info({table[1]})")}
            for name, kind in re.findall(r"ADD COLUMN IF NOT EXISTS (\w+) (\w+)", table[2]):
                if name not in there:
                    self._c.execute(f"ALTER TABLE {table[1]} ADD COLUMN {name} {kind}")
        for one in re.findall(r"CREATE (?:TABLE|INDEX).+?;|CREATE TRIGGER.+?END;", BLOCKS, re.S):
            self._c.execute(one)
