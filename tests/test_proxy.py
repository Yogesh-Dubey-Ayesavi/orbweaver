"""Every request goes the way that was asked for. The proxies here are real ones on this machine. Sites are named
*.invalid, which no name server knows: an answer can only have come through the proxy."""
import base64
import re
import socket
import struct
import threading
from pathlib import Path

import pytest
from engine_support import databases, new_database

from brabble.engine import cli, kinds
from brabble.engine import proxy as ways
from brabble.engine.crawler import Crawler
from brabble.engine.fetch import HttpFetcher
from brabble.engine.profile import load_profile
from brabble.engine.proxy import Proxy, ProxyError, resolve
from brabble.engine.render import Renderer
from brabble.engine.store import DDL
from orbweaver import Orbweaver, RecipeError

RECIPE = """
name: offers
find: Discounts on software and tools.
sources: [http://deals.invalid/offers]
schema: {type: object, properties: {name: {type: string}, saving: {type: string, description: How much is taken off the price}}}
"""
LIST = "<html><title>Offers</title><h1>Offers</h1><ul>" + "".join(
    f'<li class="deal"><h3 class="name"><a href="/offers/{i}">Handy Tool {i}</a></h3><p class="saving">{i}0% off</p></li>' for i in range(1, 7)) + "</ul></html>"
SCRIPTED = "<html><title>x</title><body><div id=a></div><script>fetch('/data.json').then(r=>r.json()).then(d=>{document.getElementById('a').textContent=d.said})</script></body></html>"


class Server:
    """A small HTTP or SOCKS5 proxy that answers for the sites itself. `asked`: what it was asked for."""
    def __init__(self, socks=False, login=None):
        self.socks, self.login, self.asked = socks, login, []
        self.s = socket.create_server(("127.0.0.1", 0))
        self.port = self.s.getsockname()[1]
        threading.Thread(target=self._run, daemon=True).start()

    def _run(self):
        while True:
            try:
                c = self.s.accept()[0]
            except OSError:
                return
            threading.Thread(target=self._one, args=(c,), daemon=True).start()

    def _one(self, c):
        with c, c.makefile("rb") as f:
            try:
                host = self._socks(c, f) if self.socks else ""
                while line := f.readline().decode():
                    head = {}
                    while (h := f.readline().decode().strip()):
                        k, _, v = h.partition(":")
                        head[k.lower()] = v.strip()
                    method, target, _ = line.split()
                    if head.get("content-length"):
                        f.read(int(head["content-length"]))
                    if self.login and head.get("proxy-authorization") != "Basic " + base64.b64encode(self.login.encode()).decode():
                        c.sendall(b'HTTP/1.1 407 No\r\nProxy-Authenticate: Basic realm="p"\r\nContent-Length: 0\r\n\r\n')
                        continue
                    self.asked.append(f"{method} {host + target}")
                    if method == "CONNECT":
                        c.sendall(b"HTTP/1.1 502 No\r\nContent-Length: 0\r\n\r\n")
                        continue
                    path = "/" + target.split("/", 3)[3] if "://" in target else target
                    if path == "/moved":
                        c.sendall(b"HTTP/1.1 302 Go\r\nLocation: http://other.invalid/there\r\nContent-Length: 0\r\n\r\n")
                        continue
                    kind, body = {"/robots.txt": ("text/plain", "User-agent: *\nDisallow: /private\n"), "/data.json": ("application/json", '{"said": "' + "through " * 12 + '"}'),
                                  "/scripted": ("text/html", SCRIPTED), "/offers": ("text/html", LIST)}.get(path, ("text/html", "<html><title>t</title><h1>Hello</h1></html>"))
                    c.sendall(f"HTTP/1.1 200 OK\r\nContent-Type: {kind}\r\nContent-Length: {len(body)}\r\n\r\n{body}".encode())
            except (OSError, ValueError, struct.error):
                pass

    def _socks(self, c, f):
        f.read(f.read(2)[1])
        c.sendall(b"\x05\x00")
        kind = f.read(4)[3]
        host = f.read(f.read(1)[0]).decode() if kind == 3 else "ip:" + socket.inet_ntoa(f.read(4))
        f.read(2)
        c.sendall(b"\x05\x00\x00\x01\x00\x00\x00\x00\x00\x00")
        return host


@pytest.fixture
def server():
    made = []

    def make(**kw):
        made.append(Server(**kw))
        return made[-1]
    yield make
    for m in made:
        m.s.close()


@pytest.fixture
def clean(monkeypatch):
    for k in (*ways.ENV, *ways.ENV_EXCEPT):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setattr(ways, "load_env", lambda: None)
    return monkeypatch


def reader(proxy, **kw):
    return HttpFetcher(name="TestBot", retries=0, proxy=proxy, **kw)


def test_pages_redirects_data_calls_and_robots_go_through_it(server):
    p = server()
    f = reader(f"http://127.0.0.1:{p.port}", respect_robots=True)
    assert b"Hello" in f.fetch("http://a.invalid/x").body
    assert f.fetch("http://a.invalid/moved").final_url == "http://other.invalid/there"
    assert f.request("POST", "http://a.invalid/data.json", body="q=1").ok
    assert f.fetch("http://a.invalid/private/1").blocked == "robots"
    f.fetch("https://safe.invalid/")
    assert p.asked[0] == "GET http://a.invalid/robots.txt" and "GET http://other.invalid/there" in p.asked
    assert "POST http://a.invalid/data.json" in p.asked and "CONNECT safe.invalid:443" in p.asked
    assert not any("private" in x for x in p.asked)


def test_a_socks_proxy_also_looks_up_the_names(server):
    p = server(socks=True)
    assert b"Hello" in reader(f"socks5://127.0.0.1:{p.port}").fetch("http://a.invalid/x").body
    assert p.asked == ["GET a.invalid/x"]


@pytest.mark.parametrize("kind", ["http", "login", "socks5"])
def test_the_browser_goes_through_it_with_all_a_page_asks_for(server, kind):
    p = server(socks=kind == "socks5", login="me:p@ss:1" if kind == "login" else None)
    at = f"{'socks5' if kind == 'socks5' else 'http'}://{'me:p%40ss%3A1@' if kind == 'login' else ''}127.0.0.1:{p.port}"
    with Renderer("TestBot", proxy=at) as r:
        v = r.visit("http://a.invalid/scripted", interact=False, settle=300)
    assert "through through" in v.html, v.error
    assert any("a.invalid/data.json" in x for x in p.asked)


def test_when_the_proxy_is_gone_nothing_is_sent_straight(server):
    site, gone = server(), server()
    gone.s.close()
    at = f"http://127.0.0.1:{gone.port}"
    assert reader(at).fetch(f"http://127.0.0.1:{site.port}/x").error
    with Renderer("TestBot", proxy=at) as r:
        assert r.visit(f"http://127.0.0.1:{site.port}/x", interact=False, settle=100).error
    with pytest.raises(ProxyError, match="does not answer"):
        Orbweaver(RECIPE, proxy=at).preview()
    assert site.asked == []


def test_a_wrong_login_is_told_before_any_site_is_read(server):
    p = server(login="me:secret")
    at = f"127.0.0.1:{p.port}"
    with pytest.raises(ProxyError, match="refuses the login") as e:
        Orbweaver(RECIPE, proxy=f"http://me:hunter2@{at}").preview()
    assert "hunter2" not in str(e.value)
    with pytest.raises(ProxyError, match="asks for a name"):
        Orbweaver(RECIPE, proxy=f"http://{at}").preview()
    with pytest.raises(ProxyError, match="SOCKS"):
        Proxy(f"socks5://a:b@{at}").ready()
    assert Proxy(f"http://me:secret@{at}").ready(host="a.invalid")


def test_what_is_nearest_decides_and_none_means_straight(clean):
    clean.setenv("HTTPS_PROXY", "http://general:1")
    assert resolve().url == "http://general:1"
    clean.setenv("ORBWEAVER_PROXY", "http://ours:2")
    assert resolve().url == "http://ours:2" and resolve("${ORBWEAVER_PROXY}").url == "http://ours:2"
    o = Orbweaver(RECIPE + "proxy: http://recipe:3\nno_proxy: [Inside.example, .b.example]\n")
    assert ways.of(o.profile) == Proxy("http://recipe:3", ("inside.example", "b.example"))
    o.proxy = "program:4"
    assert ways.of(o.profile).url == "http://program:4"
    o.proxy = False
    assert not ways.of(o.profile) and not resolve("none")
    clean.setenv("NO_PROXY", "*")
    assert not resolve()


def test_straight_ignores_the_environment_and_exceptions_are_kept(server, clean):
    site, p = server(), server()
    at = f"http://127.0.0.1:{p.port}"
    for k in ("http_proxy", "ALL_PROXY"):
        clean.setenv(k, at)
    here = f"http://127.0.0.1:{site.port}/x"
    assert reader("none").fetch(here).ok and p.asked == []
    with Renderer("TestBot", proxy="none") as r:
        assert "Hello" in r.visit(here, interact=False, settle=100).html
    assert p.asked == [] and len(site.asked) >= 2
    assert reader(None).fetch(here).ok and p.asked == [f"GET {here}"]
    clean.setenv("NO_PROXY", "127.0.0.1")
    p.asked.clear()
    assert reader(None).fetch(here).ok and p.asked == []
    assert reader(Proxy(at)).fetch(here).ok and len(p.asked) == 1              # given without exceptions: NO_PROXY is not read behind its back
    assert Proxy(at, ("a.example",)).browser()["proxy"]["bypass"] == "a.example,.a.example"


def test_it_can_be_changed_between_two_calls(server):
    one, two = server(), server()
    o = Orbweaver(RECIPE, browser=False, proxy=f"http://127.0.0.1:{one.port}")
    assert o.preview()["found"] == 6
    seen = len(one.asked)
    o.proxy = f"http://127.0.0.1:{two.port}"
    assert o.preview()["found"] == 6 and len(one.asked) == seen and "GET http://deals.invalid/offers" in two.asked


def test_a_whole_run_keeps_the_password_out_of_the_database(server):
    p = server(login="me:hunter2")
    with databases() as admin:
        db = new_database(admin)
        with Orbweaver(RECIPE, db, browser=False, proxy=f"http://me:hunter2@127.0.0.1:{p.port}") as o:
            assert o.run()["listed"] == 6
            with o._store().connect() as conn:
                for t in re.findall(r"CREATE TABLE IF NOT EXISTS (\w+)", DDL):
                    assert "hunter2" not in repr(conn.execute(f"SELECT * FROM {t}").fetchall()), t
                assert conn.execute("SELECT spec FROM profiles").fetchone()["spec"]
    assert "hunter2" not in repr(ways.of(o.profile)) + str(ways.of(o.profile)) + str(o.profile.spec)


def test_the_models_download_goes_through_it(server, tmp_path, monkeypatch):
    p = server()
    monkeypatch.setattr(kinds, "MODEL", tmp_path / "model")
    monkeypatch.setattr(kinds, "SOURCE", "http://models.invalid/")
    monkeypatch.setattr(kinds.Reader, "_one", None)
    with pytest.raises(RuntimeError, match="not the file expected"):
        kinds.Reader.get(Orbweaver(RECIPE, proxy=f"http://127.0.0.1:{p.port}").profile)
    assert p.asked == ["GET http://models.invalid/onnx/model_fp16.onnx"]


def test_mistakes_are_told_without_the_password(clean):
    for bad in ("http://host", "ftp://host:1", "http://me:hunter2#@host:1", "http://host:99999", 8080):
        with pytest.raises(ProxyError) as e:
            resolve(bad)
        assert "hunter2" not in str(e.value)
    with pytest.raises(RecipeError, match="proxy: write it as"):
        Orbweaver(RECIPE + "proxy: http://host\n")
    o = Orbweaver(RECIPE + "proxy: ${NOT_SET_ANYWHERE}\n")          # a recipe can be checked where the secret is not known
    with pytest.raises(ProxyError, match="NOT_SET_ANYWHERE"):
        o.preview()


def test_the_command_takes_it_too(monkeypatch, tmp_path):
    seen = {}
    monkeypatch.setattr(cli, "_run", lambda a, profiles: seen.update(way=ways.of(profiles[0])))
    cli.main(["harvest", "--profile", "hackathons", "--proxy", "http://host:1", "--no-proxy", "a.example,b.example"])
    assert seen["way"] == Proxy("http://host:1", ("a.example", "b.example"))
    with pytest.raises(SystemExit, match="write it as"):
        cli.main(["harvest", "--profile", "hackathons", "--proxy", "http://host"])


def test_the_engine_hands_it_on(server):
    p = server()
    prof = load_profile(Path(cli.PROFILES) / "hackathons.yaml")
    prof.proxy = f"http://127.0.0.1:{p.port}"
    with Crawler.for_profile(prof, browser=True, browsers=1) as web:
        assert web.http.proxy.url == web.browsers._all[0].proxy.url == prof.proxy


def test_only_one_file_opens_connections():
    src = Path(ways.__file__).parents[2]
    own = re.compile(r"^\s*(import|from) (requests|httpx|aiohttp|curl_cffi|http\.client|socket)\b|urllib\.request|urlopen|requests\.(get|post)\(", re.M)
    assert [f.name for f in src.rglob("*.py") if own.search(f.read_text(encoding="utf-8"))] == ["proxy.py"]
    assert [f.name for f in src.rglob("*.py") if "sync_playwright()" in f.read_text(encoding="utf-8")] == ["render.py"]
