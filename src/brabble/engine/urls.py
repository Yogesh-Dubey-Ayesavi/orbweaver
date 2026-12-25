"""URL normalization. Tracking parameters go; parameters that identify a listing stay."""
import re
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

TRACKING = re.compile(
    r"^(utm_.*|fbclid|gclid|dclid|msclkid|yclid|twclid|igshid|mc_cid|mc_eid|_hsenc|_hsmi|"
    r"ref_src|ref_url|li_fat_id|ref_feature|ref_medium|_gl|trk|trackingid|spm|aff)$", re.I)
_DEFAULT_PORT = {"http": 80, "https": 443}


def url_key(url: str) -> str:
    """Canonical form used to decide whether two URLs are the same page."""
    p = urlsplit(url.strip())
    scheme = (p.scheme or "https").lower()
    host = (p.hostname or "").lower().rstrip(".")
    port = f":{p.port}" if p.port and p.port != _DEFAULT_PORT.get(scheme) else ""
    path = re.sub(r"/{2,}", "/", p.path or "/")
    if len(path) > 1:
        path = path.rstrip("/")
    query = urlencode(sorted((k, v) for k, v in parse_qsl(p.query, keep_blank_values=True)
                             if not TRACKING.match(k)))
    return urlunsplit((scheme, host + port, path, query, ""))


def absolute(base: str, href: str) -> str | None:
    """Resolve `href` against `base`; only http(s) survives."""
    try:
        u = urljoin(base, href.strip())
    except ValueError:
        return None
    return u if urlsplit(u).scheme in ("http", "https") else None


def host(url: str) -> str:
    return (urlsplit(url).hostname or "").lower()


def is_generic(url: str) -> bool:
    """A site root or bare host: shared by many listings, so never an identity."""
    p = urlsplit(url_key(url))
    return p.path in ("", "/") and not p.query
