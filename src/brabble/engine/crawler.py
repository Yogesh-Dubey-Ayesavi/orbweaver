"""The one way pages are read. Everything above this layer says what it wants; how it is got is decided here.

    with Crawler.for_profile(profile) as web:
        web.fetch(url)              a page, by plain request
        web.request("POST", url)    a data call
        web.visit(url)              a page opened in a browser

It keeps three promises, so no caller has to:
  * one site gets one request at a time, plain or browser, however many sites are read side by side;
  * a page already read in this run is not downloaded again;
  * a site that fails `give_up_after` times running is not asked again in this run: it cannot use up the time of the others;
  * browsers are shared: a few are open, started only when needed, and a caller waits for a free one.

`fetch` and `request` have HttpFetcher's signatures and `visit` has Renderer's, so a Crawler stands in for both.
"""
import os
import queue
import threading
import time
from collections import OrderedDict
from contextlib import nullcontext
from dataclasses import replace

from . import proxy as ways
from . import urls
from .fetch import FetchResult, HttpFetcher
from .render import Renderer, Visit


def default_browsers():
    """Each browser takes a few hundred MB and about a core while a page loads."""
    return int(os.environ.get("DISCOVER_BROWSERS") or max(1, min(3, (os.cpu_count() or 2) // 2)))


class PageCache:
    """Pages read in this run, the least recently used dropped first. Only good answers are kept."""
    def __init__(self, max_bytes=64_000_000, ttl=1800):
        self.max_bytes, self.ttl = max_bytes, ttl
        self._pages, self._size, self._lock = OrderedDict(), 0, threading.Lock()

    def get(self, url):
        with self._lock:
            hit = self._pages.get(url)
            if not hit:
                return None
            if time.monotonic() - hit[0] > self.ttl:
                self._drop(url)
                return None
            self._pages.move_to_end(url)
            return replace(hit[1])

    def put(self, url, res):
        if not res.ok or not res.body or len(res.body) > self.max_bytes // 8:
            return
        with self._lock:
            if url in self._pages:
                self._drop(url)
            self._pages[url] = (time.monotonic(), replace(res))
            self._size += len(res.body)
            while self._size > self.max_bytes:
                self._drop(next(iter(self._pages)))

    def forget(self, host):
        with self._lock:
            for url in [u for u in self._pages if urls.host(u) == host]:
                self._drop(url)

    def _drop(self, url):
        self._size -= len(self._pages.pop(url)[1].body)


class BrowserPool:
    """Up to `size` browsers behind Renderer's interface. `turn(host)` gives the lock held while a host is visited."""
    def __init__(self, size, make, turn=None):
        self.size, self._turn = max(1, size), turn or (lambda host: nullcontext())
        self._all = [make() for _ in range(self.size)]        # a Renderer starts its browser at its first visit
        self._free = queue.LifoQueue()                        # last used first: a quiet run starts only one
        for r in reversed(self._all):
            self._free.put(r)

    def visit(self, url, interact=True, settle=3500):
        with self._turn(urls.host(url)):                      # the site's turn first, so no browser idles waiting for it
            r = self._free.get()
            try:
                return r.visit(url, interact, settle)
            finally:
                self._free.put(r)

    def close(self):
        for r in self._all:
            r.__exit__()


class Crawler:
    def __init__(self, fetcher, browsers=None, cache=None, give_up_after=0):
        self.http, self.browsers, self.cache = fetcher, browsers, cache or PageCache()
        self.limiter = fetcher.limiter
        self.stats = {"downloads": 0, "reused": 0, "visits": 0}
        self._lock = threading.Lock()
        self.give_up_after, self._failures = give_up_after, {}

    @classmethod
    def for_profile(cls, profile, browser=True, browsers=None):
        c = profile.crawl
        way = ways.of(profile).ready(browser, next((urls.host(s["url"]) for s in profile.sources), None))
        http = HttpFetcher(c["min_delay"], c["timeout"], c["retries"], c["respect_robots"], at_once=c["at_once"], proxy=way)
        pool = BrowserPool(browsers or default_browsers(), lambda: Renderer(http.name, proxy=way), http.limiter.one) if browser else None
        return cls(http, pool, give_up_after=c["give_up_after"])

    # ---- sites that do not answer ---------------------------------------------------------------
    def given_up(self, url):
        return bool(self.give_up_after) and self._failures.get(urls.host(url), 0) >= self.give_up_after

    def _heard(self, url, res):
        """Count failures in a row. 'Not found' is an answer; a refusal, a timeout or a server error is not."""
        if not self.give_up_after:
            return res
        gone = bool(res.blocked) or (bool(res.error) and not str(res.error).startswith("http_4") and res.error != "response too large")
        with self._lock:
            host = urls.host(url)
            self._failures[host] = self._failures.get(host, 0) + 1 if gone else 0
            if gone and self._failures[host] == self.give_up_after:
                self.stats["sites_given_up"] = self.stats.get("sites_given_up", 0) + 1
        return res

    def _set_aside(self, url):
        self._count("not_asked")
        return FetchResult(url=url, error="this site stopped answering: left for the next run")

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self.browsers:
            self.browsers.close()

    def _count(self, what):
        with self._lock:
            self.stats[what] = self.stats.get(what, 0) + 1

    def fetch(self, url, etag=None, last_modified=None):
        asks_if_changed = bool(etag or last_modified)
        page = url.split("#")[0]
        hit = None if asks_if_changed else self.cache.get(page)
        if hit:
            self._count("reused")
            hit.url = url
            return hit
        if self.given_up(url):
            return self._set_aside(url)
        res = self._heard(url, self.http.fetch(url, etag, last_modified))
        self._count("downloads")
        self.cache.put(page, res)
        return res

    def forget(self, url):
        """Read this site's pages anew: what we hold of it looked wrong."""
        self.cache.forget(urls.host(url))

    def request(self, method, url, body=None, headers=None):
        if self.given_up(url):
            return self._set_aside(url)
        self._count("downloads")
        return self._heard(url, self.http.request(method, url, body, headers))

    @property
    def renderer(self):
        """What to hand to code that takes a renderer: this, or None when no browser is allowed."""
        return self if self.browsers else None

    def visit(self, url, interact=True, settle=3500):
        no = self.http.barred(url) if hasattr(self.http, "barred") else None
        if no:
            return Visit(url, blocked=no)
        self._count("visits")
        return self.browsers.visit(url, interact, settle)

    def another(self):
        """Renderer's way to work side by side; the pool already does."""
        return _Shared(self)


class _Shared:
    """A share in the pool whose owner may close it without closing the pool."""
    def __init__(self, crawler):
        self.visit, self.another = crawler.visit, crawler.another

    def __exit__(self, *exc):
        pass
