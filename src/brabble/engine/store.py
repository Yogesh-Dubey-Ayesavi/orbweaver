"""Where everything is kept: one SQLite file, or a PostgreSQL database when its address is given. The tables are the same.
Relational columns carry identity and scheduling; JSON carries the profile-specific record, evidence and provenance."""
import functools
import os
import queue
import threading
from contextlib import contextmanager
from pathlib import Path

from ..config import load_env
from . import sqlite

DDL = """
CREATE TABLE IF NOT EXISTS profiles(
  name text, version int, spec_hash text, schema_hash text, spec jsonb, created_at timestamptz DEFAULT now(),
  PRIMARY KEY(name, version));
CREATE TABLE IF NOT EXISTS runs(
  id bigserial PRIMARY KEY, profile text NOT NULL, kind text, started_at timestamptz, finished_at timestamptz,
  status text, stats jsonb DEFAULT '{}');
CREATE INDEX IF NOT EXISTS runs_profile ON runs(profile, kind, started_at);
CREATE TABLE IF NOT EXISTS sources(
  profile text, url_key text, url text, priority int, last_status text, last_detail text,
  last_attempt timestamptz, last_success timestamptz, failures int DEFAULT 0, PRIMARY KEY(profile, url_key));
CREATE TABLE IF NOT EXISTS queue(
  id bigserial PRIMARY KEY, run_id bigint, profile text, url_key text, url text, lead_url text, kind text,
  priority int, depth int, status text DEFAULT 'pending', detail text, UNIQUE(run_id, profile, url_key));
CREATE TABLE IF NOT EXISTS documents(
  id bigserial PRIMARY KEY, url_key text UNIQUE, url text, final_url text, status int, content_type text,
  etag text, last_modified text, content_hash text, body bytea, fetched_at timestamptz, checked_at timestamptz);
CREATE TABLE IF NOT EXISTS extractions(
  cache_key text PRIMARY KEY, doc_id bigint REFERENCES documents(id) ON DELETE CASCADE, profile text,
  candidates jsonb, created_at timestamptz DEFAULT now());
CREATE TABLE IF NOT EXISTS entities(
  id bigserial PRIMARY KEY, profile text NOT NULL, status text NOT NULL DEFAULT 'active',
  published boolean NOT NULL DEFAULT false, canonical jsonb NOT NULL DEFAULT '{}', provenance jsonb NOT NULL DEFAULT '{}',
  blocks text[] NOT NULL DEFAULT '{}', merged_into bigint REFERENCES entities(id),
  created_at timestamptz, updated_at timestamptz, last_seen timestamptz, expired_at timestamptz);
ALTER TABLE entities ADD COLUMN IF NOT EXISTS held text[];
CREATE INDEX IF NOT EXISTS entities_profile ON entities(profile, status);
CREATE INDEX IF NOT EXISTS entities_blocks ON entities USING gin(blocks);
CREATE TABLE IF NOT EXISTS observations(
  id bigserial PRIMARY KEY, profile text NOT NULL, source_id text NOT NULL, entity_id bigint NOT NULL REFERENCES entities(id),
  url text, doc_url_key text, lead_url text, priority int DEFAULT 9, fields jsonb NOT NULL, evidence jsonb NOT NULL,
  valid boolean, errors jsonb, closed boolean DEFAULT false, content_hash text,
  first_seen timestamptz, last_seen timestamptz, last_fetched timestamptz, UNIQUE(profile, source_id));
CREATE INDEX IF NOT EXISTS observations_entity ON observations(entity_id);
CREATE TABLE IF NOT EXISTS observation_keys(
  obs_id bigint REFERENCES observations(id) ON DELETE CASCADE, profile text, key_name text, key_value text,
  PRIMARY KEY(obs_id, key_name));
CREATE INDEX IF NOT EXISTS observation_keys_lookup ON observation_keys(profile, key_name, key_value);
CREATE TABLE IF NOT EXISTS changes(
  id bigserial PRIMARY KEY, entity_id bigint, observation_id bigint, run_id bigint, kind text, field text,
  old jsonb, new jsonb, detail jsonb, at timestamptz);
CREATE INDEX IF NOT EXISTS changes_entity ON changes(entity_id, at);
CREATE TABLE IF NOT EXISTS reviews(
  id bigserial PRIMARY KEY, profile text, observation_id bigint, entity_id bigint, score real, detail jsonb,
  status text DEFAULT 'open', created_at timestamptz, decided_at timestamptz, UNIQUE(observation_id, entity_id));
CREATE TABLE IF NOT EXISTS site_plans(
  profile text, url_key text, url text, status text, reason text, plan jsonb, stats jsonb DEFAULT '{}', steps jsonb DEFAULT '[]',
  learned_at timestamptz, harvested_at timestamptz, PRIMARY KEY(profile, url_key));
ALTER TABLE site_plans ADD COLUMN IF NOT EXISTS score real, ADD COLUMN IF NOT EXISTS retired_at timestamptz,
  ADD COLUMN IF NOT EXISTS judged_from timestamptz, ADD COLUMN IF NOT EXISTS crawl_rest timestamptz;
CREATE TABLE IF NOT EXISTS site_history(
  profile text, url_key text, run_id bigint, at timestamptz, ok boolean, requests int, live int, only_here int, new int,
  fill real, note text, PRIMARY KEY(profile, url_key, run_id));
CREATE TABLE IF NOT EXISTS site_pages(
  profile text, url_key text, site text, url text, how text, via text, lastmod timestamptz, depth int, rank real,
  status text DEFAULT 'new', note text, found_at timestamptz, read_at timestamptz, due_at timestamptz, PRIMARY KEY(profile, url_key));
CREATE TABLE IF NOT EXISTS run_lists(
  run_id bigint, url_key text, result jsonb, PRIMARY KEY(run_id, url_key));
CREATE TABLE IF NOT EXISTS kind_points(text_key text PRIMARY KEY, point bytea);
CREATE TABLE IF NOT EXISTS snapshots(
  profile text PRIMARY KEY, taken_at timestamptz, records jsonb, reread boolean DEFAULT false);
CREATE TABLE IF NOT EXISTS run_done(
  run_id bigint, key text, PRIMARY KEY(run_id, key));
CREATE INDEX IF NOT EXISTS site_pages_due ON site_pages(profile, site, due_at);
"""


def limits():
    """Never wait forever on the database: a server that does not answer, a connection that died on the way, a query
    stuck behind a lock. Seconds, from the environment; 0 turns one off."""
    connect = int(os.environ.get("DISCOVER_DB_CONNECT_TIMEOUT", "15"))
    statement = int(os.environ.get("DISCOVER_DB_STATEMENT_TIMEOUT", "600"))
    out = {"keepalives": 1, "keepalives_idle": 30, "keepalives_interval": 10, "keepalives_count": 5}
    if connect:
        out["connect_timeout"] = connect
    if statement:
        out["options"] = f"-c statement_timeout={statement * 1000}"
    return out


def where(given=None, folder="."):
    """The database to use: the one given, else DISCOVER_DATABASE_URL (also from .env), else a file in `folder`."""
    load_env()
    return str(given or os.environ.get("DISCOVER_DATABASE_URL") or Path(folder) / "orbweaver.db")


def is_postgres(url):
    return str(url).startswith(("postgresql://", "postgres://")) or "dbname=" in str(url)


@functools.cache
def _psycopg():
    try:
        import psycopg
        import psycopg.rows
        from psycopg.types.json import JsonbDumper
    except ImportError as e:
        raise RuntimeError('a PostgreSQL address was given, but its driver is not installed: python -m pip install -e ".[postgres]"') from e

    class Dumper(JsonbDumper):
        def dump(self, v):
            return super().dump(v.obj)
    psycopg.adapters.register_dumper(J, Dumper)
    return psycopg


class Store:
    """`url`: the path of a SQLite file (made when it is not there), or postgresql://..."""
    def __init__(self, url):
        self.url, self.postgres = str(url), is_postgres(url)
        if not self.postgres:
            self.url = self.url.removeprefix("sqlite:///")
            if "://" in self.url:
                raise ValueError("database: the path of a file, or an address starting with postgresql://")
        self._idle = queue.LifoQueue()
        self._slots = threading.BoundedSemaphore(int(os.environ.get("DISCOVER_DB_SAVERS", "8")))

    def connect(self):
        if not self.postgres:
            return sqlite.Connection(self.url)
        pg = _psycopg()
        return pg.connect(self.url, row_factory=pg.rows.dict_row, **limits())

    @contextmanager
    def tx(self):
        """One transaction on a connection kept open between saves: connecting anew for each costs more than the save
        when the database is far away. At most DISCOVER_DB_SAVERS at once; do not open one inside another."""
        with self._slots:
            try:
                conn = self._idle.get_nowait()
            except queue.Empty:
                conn = self.connect()
            try:
                with conn.transaction():
                    yield conn
            except BaseException:
                conn.close()               # it may be the connection that broke: the next save starts a new one
                raise
            self._idle.put(conn)

    def close(self):
        while True:
            try:
                self._idle.get_nowait().close()
            except queue.Empty:
                return

    def init(self):
        with self.connect() as conn:
            if self.postgres:
                conn.execute("SELECT pg_advisory_xact_lock(4242)")
                conn.execute(DDL)
            else:
                conn.create(DDL)


class J:
    """A value to be stored as JSON."""
    def __init__(self, obj):
        self.obj = obj


# ---- one at a time ----------------------------------------------------------------------------
def turn(conn, key):
    """Nobody else saves under `key` until this transaction ends."""
    if isinstance(conn, sqlite.Connection):
        conn.begin()
    else:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (key,))


def hold(conn, key):
    """Hold `key` for as long as the connection lives; False when another one does."""
    if isinstance(conn, sqlite.Connection):
        return conn.alone(key)
    return conn.execute("SELECT pg_try_advisory_lock(hashtext(%s)) AS got", (key,)).fetchone()["got"]


def let_go(conn, key):
    if isinstance(conn, sqlite.Connection):
        conn.let_go(key)
    elif not conn.closed and not conn.broken:
        conn.execute("SELECT pg_advisory_unlock(hashtext(%s))", (key,))


def register_profile(conn, profile):
    conn.execute(
        "INSERT INTO profiles(name, version, spec_hash, schema_hash, spec) VALUES (%s,%s,%s,%s,%s) "
        "ON CONFLICT (name, version) DO UPDATE SET spec_hash=EXCLUDED.spec_hash, schema_hash=EXCLUDED.schema_hash, spec=EXCLUDED.spec",
        (profile.name, profile.version, profile.spec_hash, profile.schema.hash, J(profile.spec)))
