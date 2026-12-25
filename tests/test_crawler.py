"""The crawler layer: shared browsers, one request at a time per site, pages read once, kept connections."""
import threading
import time
from concurrent.futures import ThreadPoolExecutor

import pytest

from brabble.engine.fetch import FetchResult, HostLimiter
from brabble.engine.render import Visit
from brabble.engine.crawler import BrowserPool, PageCache, Crawler
from brabble.engine.store import Store


class FakeHttp:
    def __init__(self):
        self.limiter, self.asked = HostLimiter(), []

    def fetch(self, url, etag=None, last_modified=None):
        self.asked.append(url)
        if "bad" in url:
            return FetchResult(url=url, status=500, error="http_500")
        return FetchResult(url=url, status=304 if etag else 200, body=None if etag else b"<p>hi</p>")


class Watch:
    """Counts how many visits are open at once, in all and per host."""
    def __init__(self):
        self.lock, self.now, self.most, self.per_host, self.closed = threading.Lock(), 0, 0, {}, 0

    def make(self):
        watch = self

        class Fake:
            def visit(self, url, interact=True, settle=0):
                host = url.split("/")[2]
                with watch.lock:
                    watch.now += 1
                    watch.most = max(watch.most, watch.now)
                    here = watch.per_host.setdefault(host, [0, 0])
                    here[0] += 1
                    here[1] = max(here)
                time.sleep(0.05)
                with watch.lock:
                    watch.now -= 1
                    here[0] -= 1
                if "crash" in url:
                    raise RuntimeError("lost")
                return Visit(url, status=200, html="x")

            def __exit__(self, *exc):
                watch.closed += 1
        return Fake()


def test_browsers_work_side_by_side_but_never_twice_on_one_site():
    w = Watch()
    pool = BrowserPool(3, w.make, HostLimiter().one)
    urls = [f"https://s{i % 5}.example/{i}" for i in range(20)]
    with ThreadPoolExecutor(20) as ex:
        assert [v.url for v in ex.map(pool.visit, urls)] == urls
    assert w.most == 3 and all(most == 1 for _, most in w.per_host.values())
    pool.close()
    assert w.closed == 3


def test_a_crash_gives_the_browser_back():
    pool = BrowserPool(1, Watch().make)
    with pytest.raises(RuntimeError):
        pool.visit("https://a.example/crash")
    assert pool.visit("https://a.example/fine").html == "x"


def test_a_page_is_downloaded_once_and_failures_are_asked_again():
    http = FakeHttp()
    web = Crawler(http)
    first = web.fetch("https://a.example/x")
    first.status = 0                                          # what a caller does to its copy stays with it
    again = web.fetch("https://a.example/x#part")
    assert again.status == 200 and again.body == b"<p>hi</p>" and len(http.asked) == 1
    web.fetch("https://a.example/bad"), web.fetch("https://a.example/bad")
    assert len(http.asked) == 3
    assert web.fetch("https://a.example/x", etag="e").not_modified and len(http.asked) == 4
    web.forget("https://a.example/")
    web.fetch("https://a.example/x")
    assert len(http.asked) == 5 and web.renderer is None


def test_the_cache_stays_within_its_size():
    c = PageCache(max_bytes=8000)
    for i in range(20):
        c.put(str(i), FetchResult(url=str(i), status=200, body=b"x" * 900))
    assert c._size <= 8000 and c.get("0") is None and c.get("19")
    c.put("huge", FetchResult(url="huge", status=200, body=b"x" * 5000))
    assert c.get("huge") is None


def test_saves_share_connections_and_a_failed_one_leaves_nothing(db_url):
    store = Store(db_url)
    opened, connect = [], store.connect
    store.connect = lambda: opened.append(1) or connect()
    with store.tx() as tx:
        tx.execute("CREATE TABLE t(n int)")

    def save(i):
        with store.tx() as tx:
            tx.execute("INSERT INTO t VALUES (%s)", (i,))
            if i % 10 == 0:
                raise ValueError(i)

    def quiet(i):
        try:
            save(i)
        except ValueError:
            pass
    with ThreadPoolExecutor(20) as ex:
        list(ex.map(quiet, range(100)))
    with store.tx() as tx:
        assert tx.execute("SELECT count(*) AS n FROM t").fetchone()["n"] == 90
    assert len(opened) <= 8 + 10 + 1
    store.close()


def test_a_data_call_told_to_slow_down_is_asked_again():
    from brabble.engine.fetch import HttpFetcher

    class Answer:
        def __init__(self, code):
            self.status_code, self.url, self.content = code, "https://a.example/api", b"{}"
            self.headers = {"retry-after": "0"} if code == 429 else {}

    class Session:
        codes = [429, 200]

        def request(self, *a, **k):
            return Answer(self.codes.pop(0))
    f = HttpFetcher(name="TestBot")
    f._session = Session
    assert f.request("GET", "https://a.example/api").status == 200 and not Session.codes


def test_a_pause_grows_while_a_site_is_busy_and_eases_when_it_answers():
    lim = HostLimiter()
    for _ in range(10):
        lim.overloaded("busy.example")
    assert lim._pause["busy.example"] == lim.MAX_PAUSE
    lim.answered("busy.example")
    assert lim._pause["busy.example"] == pytest.approx(21)
    for _ in range(20):
        lim.answered("busy.example")
    assert "busy.example" not in lim._pause
    lim.answered("calm.example")
    assert not lim._pause
