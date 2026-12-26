"""Test helpers for the discovery engine: throwaway databases, a fixture web, a fake clock."""
import hashlib
import os
import shutil
import subprocess
import tempfile
import uuid
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path

from brabble.engine import urls
from brabble.engine.fetch import FetchResult

FIXTURES = Path(__file__).parent / "fixtures" / "engine"


def _pg_bin():
    found = shutil.which("initdb")
    if found:
        return Path(found).parent
    for v in ("17", "16", "15", "14"):
        p = Path(f"/opt/homebrew/opt/postgresql@{v}/bin")
        if (p / "initdb").exists():
            return p
    raise RuntimeError("PostgreSQL not found: install it or set DISCOVER_TEST_DATABASE_URL to an admin URL")


@contextmanager
def databases():
    """Where new_database makes them: a folder of SQLite files, or with ORBWEAVER_TEST_DB=postgres a server. Uses DISCOVER_TEST_DATABASE_URL if set, else a private cluster in a temp dir."""
    if os.environ.get("ORBWEAVER_TEST_DB", "sqlite") != "postgres":
        with tempfile.TemporaryDirectory(prefix="dbt") as folder:
            yield folder
        return
    if os.environ.get("DISCOVER_TEST_DATABASE_URL"):
        yield os.environ["DISCOVER_TEST_DATABASE_URL"]
        return
    bindir, tmp = _pg_bin(), tempfile.mkdtemp(prefix="pgt")
    data, port = f"{tmp}/data", 54329
    subprocess.run([bindir / "initdb", "-D", data, "-A", "trust", "-U", "postgres", "-E", "UTF8"], check=True, capture_output=True)
    subprocess.run([bindir / "pg_ctl", "-D", data, "-o", f"-c listen_addresses='' -c unix_socket_directories={tmp} -p {port}",
                    "-l", f"{tmp}/log", "-w", "start"], check=True, capture_output=True)
    try:
        yield f"postgresql://postgres@/postgres?host={tmp}&port={port}"
    finally:
        subprocess.run([bindir / "pg_ctl", "-D", data, "-m", "immediate", "stop"], capture_output=True)
        shutil.rmtree(tmp, ignore_errors=True)


def new_database(admin_url) -> str:
    name = "t_" + uuid.uuid4().hex[:10]
    if not admin_url.startswith("postgres"):
        return f"{admin_url}/{name}.db"
    import psycopg
    with psycopg.connect(admin_url, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    return admin_url.replace("/postgres?", f"/{name}?") if "/postgres?" in admin_url else admin_url.rsplit("/", 1)[0] + "/" + name


class FakeClock:
    def __init__(self, start=datetime(2026, 3, 1, 12, 0, tzinfo=timezone.utc)):
        self.t = start

    def __call__(self):
        return self.t

    def advance(self, **kw):
        self.t += timedelta(**kw)
        return self.t


class FixtureFetcher:
    """Serves saved pages from tests/fixtures/engine/sites/<host>/<path>. Same interface as HttpFetcher."""
    def __init__(self, root=FIXTURES / "sites"):
        self.root, self.calls = Path(root), []
        self.bodies, self.failures, self.redirects = {}, {}, {}     # url_key -> bytes | ('blocked'|'error'|'status', value)

    def set(self, url, body):
        self.bodies[urls.url_key(url)] = body.encode() if isinstance(body, str) else body

    def fail(self, url, kind, value):
        self.failures[urls.url_key(url)] = (kind, value)

    def redirect(self, url, target):
        self.redirects[urls.url_key(url)] = target

    def fail_host(self, host, kind, value):
        self.failures[("host", host)] = (kind, value)

    def clear_failures(self):
        self.failures.clear()

    def edit(self, url, old, new):
        body = self.read(url).decode()
        assert old in body, f"{old!r} not in fixture {url}"
        self.set(url, body.replace(old, new))

    def _path(self, url):
        from urllib.parse import urlsplit
        p = urlsplit(url)
        rel = p.path.strip("/") or "index"
        base = self.root / p.hostname
        if Path(rel).suffix:
            return base / rel
        return base / f"{rel}.html" if (base / f"{rel}.html").exists() else base / rel / "index.html"

    def read(self, url):
        key = urls.url_key(url)
        if key in self.bodies:
            return self.bodies[key]
        path = self._path(url)
        return path.read_bytes() if path.exists() else None

    def fetch(self, url, etag=None, last_modified=None):
        self.calls.append(url)
        key = urls.url_key(url)
        if key in self.redirects:
            res = self.fetch(self.redirects[key])
            res.url = url
            return res
        from urllib.parse import urlsplit
        hit = self.failures.get(key) or self.failures.get(("host", urlsplit(url).hostname))
        if hit:
            kind, value = hit
            return FetchResult(url=url, blocked=value) if kind == "blocked" else \
                FetchResult(url=url, error=value) if kind == "error" else FetchResult(url=url, status=value, error=f"http_{value}")
        body = self.read(url)
        if body is None:
            return FetchResult(url=url, status=404, error="http_404")
        tag = '"' + hashlib.sha256(body).hexdigest()[:12] + '"'
        ctype = "application/xml" if url.endswith(".xml") else "text/plain" if url.endswith(".txt") else "text/html; charset=utf-8"
        if etag == tag:
            return FetchResult(url=url, status=304, final_url=url, etag=tag, content_type=ctype)
        return FetchResult(url=url, status=200, final_url=url, body=body, etag=tag, content_type=ctype)
