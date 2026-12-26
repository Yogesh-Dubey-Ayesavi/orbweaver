"""Which way requests go out: straight, or through a proxy. Worked out each time a run starts, never when installing.

The first of these that says something decides:
  1. what the program or the command gives      Orbweaver(recipe, proxy=...), --proxy
  2. the recipe or profile                      proxy: ${MY_PROXY}
  3. the environment, or .env                   ORBWEAVER_PROXY, then HTTPS_PROXY, ALL_PROXY, HTTP_PROXY
`none` (or False) at any of them means: straight, whatever the later ones say.

One Proxy serves pages, data calls, robots.txt, the browser and the model's download alike. When the proxy does not
answer, requests fail; none is ever sent straight instead.
"""
import base64
import os
import re
import socket
import ssl
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from ..config import load_env

SCHEMES = {"http", "https", "socks5"}
STRAIGHT = {"none", "direct", "off", "false", "no"}
ENV = ("ORBWEAVER_PROXY", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy", "HTTP_PROXY", "http_proxy")
ENV_EXCEPT = ("ORBWEAVER_NO_PROXY", "NO_PROXY", "no_proxy")


class ProxyError(ValueError):
    """The proxy setting cannot be used, or the proxy does not answer. Never repeats a password."""


@dataclass(frozen=True, repr=False)
class Proxy:
    url: str | None = None          # None: straight
    exceptions: tuple = ()          # hosts asked straight, with everything under them

    def __bool__(self):
        return self.url is not None

    def __repr__(self):
        return f"Proxy({self})"

    def __str__(self):
        if not self.url:
            return "no proxy"
        u = urlsplit(self.url)
        return f"{u.scheme}://{'***@' if u.username else ''}{u.netloc.rpartition('@')[2]}"

    def session(self, **kw):
        """A curl_cffi session that goes this way and does not look at the environment by itself."""
        from curl_cffi import CurlOpt, requests
        way = re.sub("^socks5:", "socks5h:", self.url) if self.url else ""       # h: the proxy looks up names too, so none is asked for here
        return requests.Session(trust_env=False, proxies={"all": way} if way else None,
                                curl_options={CurlOpt.NOPROXY: ",".join(self.exceptions)}, **kw)

    def browser(self):
        """Launch options for Playwright's Chromium."""
        if not self.url:
            return {"args": ["--no-proxy-server"]}
        u = urlsplit(self.url)
        out = {"server": f"{u.scheme}://{u.netloc.rpartition('@')[2]}"}
        if u.username:
            out.update(username=unquote(u.username), password=unquote(u.password or ""))
        if self.exceptions:
            out["bypass"] = ",".join(x for e in self.exceptions for x in ((e,) if re.fullmatch(r"[\d.:/\[\]a-f]+", e) else (e, "." + e)))
        return {"proxy": out, "args": ["--force-webrtc-ip-handling-policy=disable_non_proxied_udp"]}      # WebRTC would go around it

    def ready(self, browser=True, host=None):
        """Raise ProxyError now if it cannot work, rather than have every site fail for it. `host`: a site about to be read,
        named to the proxy to see whether it takes the login."""
        if not self.url:
            return self
        u = urlsplit(self.url)
        if browser and u.scheme == "socks5" and u.username:
            raise ProxyError(f"proxy {self}: the browser cannot log in to a SOCKS proxy; use the proxy's http:// address, or turn the browser off")
        try:
            with socket.create_connection((u.hostname, u.port), timeout=10) as s:
                if u.scheme == "socks5" or not host:
                    return self
                if u.scheme == "https":
                    s = ssl.create_default_context().wrap_socket(s, server_hostname=u.hostname)
                login = f"{unquote(u.username)}:{unquote(u.password or '')}" if u.username else None
                auth = f"Proxy-Authorization: Basic {base64.b64encode(login.encode()).decode()}\r\n" if login else ""
                s.sendall(f"CONNECT {host}:443 HTTP/1.1\r\nHost: {host}:443\r\n{auth}\r\n".encode())
                try:
                    said = s.recv(64)
                except TimeoutError:           # slow to reach that site: says nothing about the login
                    said = b""
        except OSError as e:
            raise ProxyError(f"proxy {self} does not answer: {e}") from e
        if re.match(rb"HTTP/1\.\d 407", said):
            raise ProxyError(f"proxy {self} refuses the login: check the name and password" if u.username else f"proxy {self} asks for a name and password")
        return self


def read(value, where="proxy"):
    """A setting as it was written -> a Proxy without exceptions, or None when it says nothing."""
    if value is None or value == "":
        return None
    if value is False:
        return Proxy()
    if not isinstance(value, str):
        raise ProxyError(f"{where}: an address such as http://host:8080, or none")

    def fill(m):
        if not os.environ.get(m[1]):
            raise ProxyError(f"{where}: ${{{m[1]}}} is not set in the environment")
        return os.environ[m[1]]
    value = re.sub(r"\$\{(\w+)\}", fill, value).strip()
    if value.lower() in STRAIGHT:
        return Proxy()
    value = re.sub(r"^socks5h:", "socks5:", value if "://" in value else "http://" + value, flags=re.I)
    try:
        u = urlsplit(value)
        ok = u.hostname and u.port and u.path in ("", "/") and not u.query and not u.fragment
    except ValueError:
        ok = False
    if not ok:             # the value may hold a password: it is not repeated
        raise ProxyError(f"{where}: write it as http://host:port or http://name:password@host:port (in a password, write @ : / # ? % as %40 %3A %2F %23 %3F %25)")
    if u.scheme not in SCHEMES:
        raise ProxyError(f"{where}: {u.scheme}:// is not supported; use {', '.join(sorted(SCHEMES))}")
    return Proxy(f"{u.scheme}://{u.netloc}")


def sound(value):
    """Raise ProxyError if this is badly written. A ${NAME} is looked up only when a run starts."""
    if not (isinstance(value, str) and "${" in value):
        read(value)


def hosts(value):
    """'a.example, .b.example' or a list -> hosts in one spelling."""
    items = value.split(",") if isinstance(value, str) else value or ()
    if not all(isinstance(x, str) for x in items):
        raise ProxyError("no_proxy: a list of host names")
    return tuple(dict.fromkeys(x.strip().lower().removeprefix("*.").lstrip(".") for x in items if x.strip()))


def resolve(proxy=None, no_proxy=None):
    """What holds right now. `proxy` may be a Proxy already."""
    if isinstance(proxy, Proxy):
        return proxy
    load_env()
    got = read(proxy)
    if got is None:
        got = next((p for p in (read(os.environ.get(k), k) for k in ENV) if p is not None), Proxy())
    if not got:
        return got
    except_ = hosts(no_proxy if no_proxy is not None else next((os.environ[k] for k in ENV_EXCEPT if os.environ.get(k)), ""))
    return Proxy() if "*" in except_ else Proxy(got.url, except_)


def options(parser):
    parser.add_argument("--proxy", metavar="ADDRESS", help="send every request through this proxy (http://, https:// or socks5://); 'none' to use none")
    parser.add_argument("--no-proxy", metavar="HOSTS", help="hosts to reach without it, separated by commas")


def of(profile):
    """The way out for a profile. Read anew at each call, so a setting changed between two runs is followed."""
    return resolve(profile.proxy, profile.no_proxy)
