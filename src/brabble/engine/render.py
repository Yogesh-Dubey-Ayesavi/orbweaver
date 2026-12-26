"""Open a page in a real browser once, to learn from it: the finished page, and the data calls behind it.

A page built by scripts fetches its data from somewhere. Watching one visit (load, scroll, press "more")
shows which call returns the records and what changes between one page of results and the next. After
that the call is replayed directly and the browser is not needed. The browser sends the crawler's own
name, and a page that answers with a block or a human check is reported, not worked around.
"""
import glob
import json
import multiprocessing
import os
import re
import signal
import sys
import threading
import time
from dataclasses import dataclass, field
from urllib.parse import parse_qsl, urlsplit

from . import proxy as ways
from .fetch import CHALLENGE_MARKERS

SKIP_TYPES = {"image", "media", "font"}
TRACKERS = re.compile(r"(google-analytics|googletagmanager|doubleclick|facebook\.|hotjar|clarity\.ms|segment\.|sentry|posthog|"
                      r"moengage|mixpanel|amplitude|intercom|crisp\.chat|nr-data|newrelic|datadog|cookie|consent|recaptcha|"
                      r"maps\.google|googleapis\.com/maps|iconify|zendesk|hubspot|tiktok|linkedin\.com/px|bing\.com)", re.I)
PRIVATE = {"cookie", "authorization", "host", "content-length", "accept-encoding", "connection", "user-agent"}
KEYED = re.compile(r"api[-_]?key|^key$|token|auth|secret|signature|session|csrf|xsrf", re.I)
MORE = re.compile(r"^\s*(load|show|view|see)?\s*(more|next|older)( \w+)?\s*[›»→>]?\s*$|^\s*[›»→]\s*$|^\s*2\s*$", re.I)


@dataclass
class Call:
    method: str
    url: str
    body: str | None
    headers: dict
    status: int
    data: object
    step: int = 0          # 0 while loading, 1.. after each scroll or press
    keyed: bool = False    # the page sent a key or token of its own with it: not ours to keep or to send


@dataclass
class Visit:
    url: str
    status: int = 0
    final_url: str = ""
    html: str = ""
    calls: list = field(default_factory=list)
    blocked: str | None = None
    error: str | None = None


def _keyed(req):
    names = list(req.headers) + [k for k, _ in parse_qsl(urlsplit(req.url).query, keep_blank_values=True)]
    return any(KEYED.search(n) and not n.lower().startswith("sec-") for n in names) or "authorization" in {n.lower() for n in req.headers}


def browser_path():
    """A headless Chromium already on this machine (Playwright's cache), newest first; None uses Playwright's own."""
    base = os.environ.get("PLAYWRIGHT_BROWSERS_PATH") or os.path.expanduser("~/Library/Caches/ms-playwright")
    found = [p for root in (base, os.path.expanduser("~/.cache/ms-playwright"))
             for p in glob.glob(f"{root}/chromium_headless_shell-*/*/*headless*shell*") if os.path.isfile(p) and os.access(p, os.X_OK)]
    return max(found, key=lambda p: int(re.search(r"shell-(\d+)", p)[1])) if found else None


class Renderer:
    """One browser in a process of its own. A page that hangs costs `hard` seconds, then that process is
    killed and the next visit starts a fresh one; it can never stall the crawl."""
    def __init__(self, name, timeout=30, hard=75, proxy=None):
        self.name, self.timeout, self.hard, self.proxy = name, timeout, hard, ways.resolve(proxy)
        self._proc = self._conn = None

    def another(self):
        """A second browser with the same settings, for work done side by side."""
        return Renderer(self.name, self.timeout, self.hard, self.proxy)

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self._stop()

    def _stop(self):
        if self._proc:
            try:
                os.killpg(self._proc.pid, signal.SIGKILL)      # the worker leads its own group: driver and browser go too
            except (ProcessLookupError, PermissionError):
                self._proc.kill()
            self._proc.join(5)
            self._conn.close()
        self._proc = self._conn = None

    def visit(self, url, interact=True, settle=3500) -> "Visit":
        if not self._proc or not self._proc.is_alive():
            self._stop()
            mp = multiprocessing.get_context("spawn")
            self._conn, theirs = mp.Pipe()
            self._proc = mp.Process(target=_serve, args=(theirs, self.name, self.timeout, self.proxy), daemon=True)
            _start(self._proc)
            theirs.close()
        try:
            self._conn.send((url, interact, settle))
            if self._conn.poll(self.hard):
                return self._conn.recv()
            why = f"page hung for {self.hard}s"
        except (EOFError, OSError):
            why = "browser process ended"
        self._stop()
        return Visit(url, error=why)


_STARTING = threading.Lock()


def _start(proc):
    """A new process reads the program's main file again, which would run a plain script a second time. It needs nothing of it."""
    main = sys.modules["__main__"]
    with _STARTING:
        kept = {k: main.__dict__.pop(k) for k in ("__file__", "__spec__") if k in main.__dict__}
        main.__spec__ = None
        try:
            proc.start()
        finally:
            main.__dict__.update(kept)


def _serve(conn, name, timeout, proxy):
    os.setsid()
    with _Browser(name, timeout, proxy) as b:
        while True:
            try:
                args = conn.recv()
            except EOFError:
                return
            conn.send(b.visit(*args))


class _Browser:
    def __init__(self, name, timeout=30, proxy=ways.Proxy()):
        self.proxy = proxy
        self.ua, self.timeout = f"{name}/1.0 (personal event reader)", timeout * 1000
        self._pw = self._browser = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        if self._browser:
            self._browser.close()
        if self._pw:
            self._pw.stop()
        self._pw = self._browser = None

    def _open(self):
        if not self._browser:
            from playwright.sync_api import sync_playwright
            self._pw = sync_playwright().start()
            self._browser = self._pw.chromium.launch(executable_path=browser_path(), **self.proxy.browser())
        return self._browser

    def visit(self, url, interact=True, settle=3500) -> Visit:
        v = Visit(url)
        step = [0]
        try:
            ctx = self._open().new_context(user_agent=self.ua, viewport={"width": 1366, "height": 900})
        except Exception as exc:  # noqa: BLE001
            v.error = f"browser: {str(exc).splitlines()[0][:150]}"
            return v
        try:
            page = ctx.new_page()
            page.route("**/*", lambda r: r.abort() if r.request.resource_type in SKIP_TYPES or TRACKERS.search(r.request.url)
                       else r.continue_())
            waiting, asked, last = [], set(), [time.monotonic()]

            def began(req):
                if req.resource_type in ("xhr", "fetch"):
                    asked.add(req)
                    last[0] = time.monotonic()

            def ended(req):
                if req in asked:
                    asked.discard(req)
                    last[0] = time.monotonic()
            page.on("request", began)
            page.on("requestfailed", ended)

            def finished(req):       # only complete answers: the body of one still streaming would block
                ended(req)
                r = req.response()
                if r and "json" in r.headers.get("content-type", ""):
                    waiting.append((r, step[0]))
            page.on("requestfinished", finished)
            page.on("dialog", lambda d: d.dismiss())
            try:
                r = page.goto(url, wait_until="domcontentloaded", timeout=self.timeout)
                v.status = r.status if r else 0
            except Exception as exc:  # noqa: BLE001
                v.error = str(exc).splitlines()[0][:150]
                return v
            page.wait_for_timeout(settle)
            try:
                page.wait_for_load_state("networkidle", timeout=6000)      # large answers may still be arriving
            except Exception:  # noqa: BLE001 - a page that never goes quiet is read as it is
                pass
            self._answered(page, asked, last)
            html = page.content()
            if v.status in (401, 403, 405, 429) or any(m.decode() in html[:20000] for m in CHALLENGE_MARKERS) \
                    or re.search(r"human verification|verify you are human", html[:20000], re.I):
                v.blocked = f"http_{v.status}" if v.status != 200 else "challenge"
                return v
            if interact:
                self._interact(page, step)
                self._answered(page, asked, last)
            v.final_url, v.html = page.url, page.content()
            for resp, st in waiting:
                try:
                    req = resp.request
                    body = resp.body()
                    if 60 < len(body) < 15_000_000:
                        v.calls.append(Call(req.method, req.url, req.post_data, {k: x for k, x in req.headers.items()
                                            if k.lower() not in PRIVATE and not KEYED.search(k) and not k.startswith(("sec-", ":"))},
                                            resp.status, json.loads(body), st, _keyed(req)))
                except Exception:  # noqa: BLE001 - a response that vanished or was not JSON teaches nothing
                    continue
        except Exception as exc:  # noqa: BLE001
            v.error = str(exc).splitlines()[0][:150]
        finally:
            ctx.close()
        return v

    @staticmethod
    def _answered(page, asked, last, quiet=0.7, most=10):
        """Wait for the data the page has asked for. The browser's own 'network idle' is told once and never taken back:
        a page that pauses and then asks for its list would be read without it."""
        end = time.monotonic() + most
        while time.monotonic() < end and (asked or time.monotonic() - last[0] < quiet):
            page.wait_for_timeout(100)

    @staticmethod
    def _interact(page, step):
        """Scroll twice, then press one 'load more' / 'next' / '2' control, so a second page of results is requested."""
        for _ in range(2):
            step[0] += 1
            page.evaluate("window.scrollTo(0, document.body.scrollHeight)")
            page.wait_for_timeout(1500)
        here = page.url
        for el in page.query_selector_all("button, a[href], [role=button]")[-400:]:
            try:
                text = (el.inner_text() or el.get_attribute("aria-label") or "").strip()
                if len(text) < 25 and MORE.match(text) and el.is_visible():
                    step[0] += 1
                    el.click(timeout=2000)
                    page.wait_for_timeout(2500)
                    break
            except Exception:  # noqa: BLE001
                continue
        if page.url.split("?")[0].rstrip("/") != here.split("?")[0].rstrip("/"):
            page.go_back(timeout=8000)
            page.wait_for_timeout(1000)
