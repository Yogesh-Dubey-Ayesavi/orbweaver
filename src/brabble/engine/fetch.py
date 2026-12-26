"""HTTP fetching: per-host rate limits, conditional requests, bounded retries, redirects.

A curl_cffi session (browser-like TLS, honest User-Agent from AGENT_NAME), sent the way proxy.py says.
Tests swap in a fixture fetcher with the same `fetch()` signature.
"""
import hashlib
import re
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from urllib.parse import urlsplit

from ..config import agent_name, product_token
from . import proxy as ways
from . import urls

BLOCK_STATUS = {401, 403, 429, 451}
TOO_FAST = re.compile(rb'"(?:status_?code|code|status)"\s*:\s*"?429\b|too many requests|exceeded the request limit|rate limit', re.I)
RETRY_STATUS = {429, 500, 502, 503, 504}
CHALLENGE_MARKERS = (b"cf-browser-verification", b"Just a moment...", b"captcha-delivery", b"Attention Required! | Cloudflare")


@dataclass
class FetchResult:
    url: str
    status: int = 0
    final_url: str | None = None
    body: bytes | None = None
    content_type: str = ""
    etag: str | None = None
    last_modified: str | None = None
    error: str | None = None
    blocked: str | None = None      # why a source refused us (robots, http_403, challenge, ...)
    elapsed: float = 0.0

    @property
    def not_modified(self):
        return self.status == 304

    @property
    def ok(self):
        return self.status in (200, 304) and not self.error and not self.blocked


@dataclass
class Doc:
    """A fetched document as the extractor sees it."""
    url: str
    final_url: str
    content_type: str
    body: bytes
    lead_url: str | None = None
    url_key: str = field(init=False)
    content_hash: str = field(init=False)

    def __post_init__(self):
        self.url_key = urls.url_key(self.url)
        self.content_hash = hashlib.sha256(self.body).hexdigest()


class Turns:
    """`most` holders at a time; it can be lowered while some are out."""
    def __init__(self, most=1):
        self.most, self._out, self._free = most, 0, threading.Condition()

    def __enter__(self):
        with self._free:
            self._free.wait_for(lambda: self._out < self.most)
            self._out += 1

    def __exit__(self, *exc):
        with self._free:
            self._out -= 1
            self._free.notify()


def refused(r):
    """(seconds the host asks for, seconds until this address can answer anew) when it turns a request down for coming too
    fast, else None. Some say so in the body of an answer marked 200, and a cache in front may go on repeating that."""
    after = r.headers.get("retry-after", "")
    if r.status_code == 429:
        ask = int(after) if after.isdigit() else None
    elif r.status_code == 200 and len(r.content) < 2000 and TOO_FAST.search(r.content):
        m = re.search(rb"(\d{1,4}) ?(second|minute)", r.content, re.I)
        ask = int(m[1]) * (60 if m[2].lower() == b"minute" else 1) if m else 60
    else:
        return None
    kept = re.search(r"max-age=(\d+)", r.headers.get("cache-control", "")) if r.status_code == 200 else None
    age = r.headers.get("age", "")
    return ask, (int(kept[1]) - (int(age) if age.isdigit() else 0) if kept else 0)


class HostLimiter:
    """No set wait: one request at a time to each host, the next as soon as the last is answered. A host that says it
    is overloaded (429, 503) is given a pause, doubled each time it says so again (up to MAX_PAUSE) and eased
    with every good answer, so one busy moment does not slow the rest of the run. `min_delay` adds a fixed pause for every host, for whoever wants one."""
    MAX_PAUSE = 30.0

    def __init__(self, min_delay=0.0, at_once=None):
        self.min_delay, self._next, self._lock = min_delay, {}, threading.Lock()
        self._pause, self._one, self.at_once = {}, {}, dict(at_once or {})
        self._sent, self._pace = {}, {}

    def lanes(self, host):
        """How many requests a host may be asked at a time: one, unless the profile says it takes more."""
        return next((n for h, n in self.at_once.items() if host == h or host.endswith("." + h)), 1)

    def wait(self, host, path=""):
        """Sleep until `host` may be asked again, and, where one address of it is counted, until that address may."""
        with self._lock:
            now, spot = time.monotonic(), (host, path)
            free = max(now, self._next.get(host, 0.0))
            at = max(free, self._next.get(spot, 0.0))
            self._next[host] = free + self.min_delay + self._pause.get(host, 0.0)      # others need not wait for this address
            if spot in self._pace:
                self._next[spot] = at + self._pace[spot]
            self._sent.setdefault(spot, deque(maxlen=2000)).append(at)
        if at > now:
            time.sleep(at - now)

    def too_fast(self, host, seconds, path=""):
        """The host counts what it is asked and we went over: nothing more for as long as it says, and from then on
        that address a fifth slower than the pace that was too much."""
        with self._lock:
            now, spot = time.monotonic(), (host, path)
            if self._next.get(host, 0.0) < now + seconds - 1:          # one refusal, not each of several at once
                lately = sum(1 for t in self._sent.get(spot, ()) if now - 60 <= t <= now)
                self._pace[spot] = min(5.0, max(self._pace.get(spot, 0.0) * 1.25, 60 / max(1, 0.8 * lately)))
                self._next[host] = now + seconds

    def one(self, host):
        """Held while a request to `host` is out: never more at once than it takes."""
        with self._lock:
            return self._one.setdefault(host, Turns(self.lanes(host)))

    def overloaded(self, host):
        with self._lock:
            self._pause[host] = min(self.MAX_PAUSE, max(1.0, 2 * self._pause.get(host, 0.0)))
            if host in self._one:
                self._one[host].most = 1                # it was too much: one at a time for the rest of the run

    def answered(self, host):
        with self._lock:
            if host in self._pause:
                self._pause[host] *= 0.7
                if self._pause[host] < 0.1:
                    del self._pause[host]


class TooFast(Exception):
    """The host still says no after the waits it asked for."""


class HttpFetcher:
    def __init__(self, min_delay=0.0, timeout=17, retries=2, respect_robots=False, max_bytes=5_000_000, name=None, at_once=None,
                 proxy=None):
        self.name = name or agent_name()
        self.token = product_token(self.name)
        self.proxy = ways.resolve(proxy)
        self.timeout, self.retries, self.max_bytes = timeout, retries, max_bytes
        self.limiter = HostLimiter(min_delay, at_once)
        self.respect_robots = respect_robots
        self._local = threading.local()
        self._robots = {}

    def _session(self):
        if not hasattr(self._local, "s"):
            self._local.s = self.proxy.session(impersonate="chrome")
            self._local.s.headers.update({"User-Agent": f"{self.name}/1.0 (personal event reader)", "Accept": "text/html,text/plain"})
        return self._local.s

    def _robots_allows(self, url):
        from .._vendor.mapsee import robots_txt
        session = self._session()
        r = self._robots.setdefault(self.token, robots_txt.Robots(session, token=self.token))
        verdict = r.check(url)
        return verdict.get("allowed") is True

    def barred(self, url):
        """Why this address is not to be asked for at all, or None."""
        return "robots" if self.respect_robots and not self._robots_allows(url) else None

    def fetch(self, url, etag=None, last_modified=None) -> FetchResult:
        t0 = time.monotonic()
        res = FetchResult(url=url, blocked=self.barred(url))
        if res.blocked:
            return res
        headers = {k: v for k, v in (("If-None-Match", etag), ("If-Modified-Since", last_modified)) if v}
        current, hops = url, 0
        try:
            while True:
                r = self._get(current, headers)
                if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("location") and hops < 5:
                    nxt = urls.absolute(current, r.headers["location"])
                    if not nxt:
                        break
                    current, hops = nxt, hops + 1
                    continue
                break
        except Exception as exc:  # noqa: BLE001 - one bad site must not stop the run
            res.error = f"{type(exc).__name__}: {str(exc)[:150]}"
            res.elapsed = time.monotonic() - t0
            return res
        res.status, res.final_url = r.status_code, current
        res.content_type = r.headers.get("content-type", "")
        res.etag, res.last_modified = r.headers.get("etag"), r.headers.get("last-modified")
        if r.status_code == 200:
            if len(r.content) > self.max_bytes:
                res.error = "response too large"
            elif any(m in r.content[:20000] for m in CHALLENGE_MARKERS) or r.headers.get("cf-mitigated"):
                res.blocked = "challenge"
            else:
                res.body = r.content
        elif r.status_code in BLOCK_STATUS:
            res.blocked = f"http_{r.status_code}"
        elif r.status_code != 304:
            res.error = f"http_{r.status_code}"
        res.elapsed = time.monotonic() - t0
        return res

    def forget(self, url):
        """Nothing is kept here; see crawler.Crawler."""

    def request(self, method, url, body=None, headers=None) -> FetchResult:
        """One data request (GET or POST) as a page's own script makes it. Same limits and identity as fetch()."""
        t0, res = time.monotonic(), FetchResult(url=url, blocked=self.barred(url))
        if res.blocked:
            return res
        head = {"Accept": "application/json, text/plain, */*", **(headers or {})}
        try:
            for attempt in range(self.retries + 1):
                self.limiter.wait(urls.host(url), urlsplit(url).path)
                try:
                    with self.limiter.one(urls.host(url)):
                        r = self._session().request(method, url, data=body, headers=head, timeout=self.timeout)
                except Exception:  # noqa: BLE001 - a dropped line or no answer in time: asked again, as for a page
                    if attempt == self.retries:
                        raise
                    time.sleep(min(2 ** attempt, 8))
                    continue
                no = refused(r)
                if no and no[0] is not None:
                    self.limiter.too_fast(urls.host(url), min(no[0] + 1, 120), urlsplit(url).path)
                    if attempt == self.retries:
                        raise TooFast(f"asked too fast, {no[0]}s to wait")
                    time.sleep(min(max(0, no[1]), 310))
                    continue
                if r.status_code in (429, 503):
                    self.limiter.overloaded(urls.host(url))
                else:
                    self.limiter.answered(urls.host(url))
                if r.status_code not in RETRY_STATUS or attempt == self.retries:
                    break
                wait = r.headers.get("retry-after", "")           # asked to slow down: wait as told, then ask once more
                time.sleep(min(int(wait), 30) if wait.isdigit() else 2 ** attempt)
            res.status, res.final_url, res.content_type = r.status_code, r.url, r.headers.get("content-type", "")
            if r.status_code in (200, 201) and len(r.content) <= self.max_bytes * 4:
                res.body, res.status = r.content, 200
            elif r.status_code in BLOCK_STATUS:
                res.blocked = f"http_{r.status_code}"
            else:
                res.error = f"http_{r.status_code}"
        except Exception as exc:  # noqa: BLE001
            res.error = f"{type(exc).__name__}: {str(exc)[:150]}"
        res.elapsed = time.monotonic() - t0
        return res

    def _get(self, url, headers):
        host = urls.host(url)
        for attempt in range(self.retries + 1):
            self.limiter.wait(host, urlsplit(url).path)
            try:
                with self.limiter.one(host):
                    r = self._session().get(url, headers=headers, allow_redirects=False, timeout=self.timeout)
            except Exception:
                if attempt == self.retries:
                    raise
                time.sleep(min(2 ** attempt, 8))
                continue
            no = refused(r)
            if no and no[0] is not None:
                self.limiter.too_fast(host, min(no[0] + 1, 120), urlsplit(url).path)
                if attempt == self.retries:
                    if r.status_code == 200:
                        raise TooFast(f"asked too fast, {no[0]}s to wait")
                    return r
                time.sleep(min(max(0, no[1]), 310))
                continue
            if r.status_code in (429, 503):
                self.limiter.overloaded(host)
            else:
                self.limiter.answered(host)
            if r.status_code in RETRY_STATUS and attempt < self.retries:
                wait = r.headers.get("retry-after", "")
                time.sleep(min(int(wait) if wait.isdigit() else 2 ** attempt, 30))
                continue
            return r
