"""Find more URLs in a fetched document: relevant links, pagination, feeds and sitemaps."""
import re
from dataclasses import dataclass
from urllib.parse import unquote, urlsplit

from lxml import etree, html as lhtml

from . import urls

SKIP_EXT = re.compile(r"\.(?:jpe?g|png|gif|svg|webp|ico|css|js|zip|gz|mp4|mp3|woff2?|pdf|docx?|xlsx?)$", re.I)
PAGE_PARAM = re.compile(r"(?:^|&)(?:page|p|pg|offset|start)=\d+", re.I)
NEXT_TEXT = re.compile(r"^\s*(?:next(?: page)?|older|more|load more|›|»|>|→)\s*$", re.I)
_XML_PARSER = etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, recover=True, huge_tree=False)


@dataclass
class Link:
    url: str
    kind: str        # 'link' (one level deeper) or 'page' (pagination, sitemap index: same depth)
    text: str = ""


def allowed_host(allowed, url):
    """Same site as a seed (or an explicitly allowed domain), subdomains included."""
    h = urls.host(url)
    return not allowed or any(h == d or h.endswith("." + d) for d in allowed)


def _under(seed, url):
    a, b = urlsplit(seed), urlsplit(url)
    return a.hostname == b.hostname and b.path.startswith(a.path.rstrip("/") + "/")


def links_from(doc, profile, extractor, seed_url=None, allowed=(), source=None) -> list[Link]:
    head = doc.body[:300].lstrip().lower()
    if "xml" in doc.content_type.lower() or head.startswith((b"<?xml", b"<rss", b"<urlset", b"<feed", b"<sitemapindex")):
        return _xml_links(doc, profile, extractor, allowed, source)
    try:
        root = lhtml.fromstring(doc.body.decode("utf-8", "replace"))
    except (etree.ParserError, ValueError):
        return []
    base = doc.final_url or doc.url
    out, seen = [], set()

    def add(href, text, kind):
        u = urls.absolute(base, href or "")
        if not u or SKIP_EXT.search(urlsplit(u).path) or not allowed_host(allowed, u):
            return
        k = urls.url_key(u)
        if k in seen or k == doc.url_key:
            return
        seen.add(k)
        out.append(Link(u, kind, text))

    for a in root.xpath("//a[@href]"):
        text = " ".join(a.text_content().split()) or (a.get("title") or "")
        href = a.get("href")
        target = urlsplit(urls.absolute(base, href or "") or "")
        numbered = target.path == urlsplit(base).path and bool(PAGE_PARAM.search(target.query))   # ?page=2, ?page=3 ...
        if a.get("rel") and "next" in a.get("rel").lower().split() or NEXT_TEXT.match(text) or numbered:
            add(href, text, "page")
            continue
        u = urls.absolute(base, href or "")
        if not u:
            continue
        probe = f"{text} {a.get('title') or ''} {unquote(urlsplit(u).path)}"
        if extractor.terms(source)[0]:
            relevant = extractor.is_relevant(probe, source)
        else:   # no keywords: follow what lives under the seed we came from
            relevant = bool(seed_url) and _under(seed_url, u) and extractor.is_relevant(probe, source)
        if relevant:
            add(href, text, "link")
    for tag in root.xpath("//link[@rel='alternate'][contains(@type,'rss') or contains(@type,'atom')]"):
        add(tag.get("href"), "feed", "link")
    return out


def _xml_links(doc, profile, extractor, allowed, source=None) -> list[Link]:
    root = etree.fromstring(doc.body, _XML_PARSER)
    if root is None:
        return []
    out = []
    kind_root = etree.QName(root).localname
    base = doc.final_url or doc.url
    for el in root.iter():
        name = etree.QName(el).localname if isinstance(el.tag, str) else ""
        if kind_root in ("urlset", "sitemapindex") and name == "loc":
            u, text, kind = (el.text or "").strip(), "", "page" if kind_root == "sitemapindex" else "link"
        elif kind_root in ("rss", "feed", "RDF") and name in ("item", "entry"):
            link = next((c for c in el if isinstance(c.tag, str) and etree.QName(c).localname == "link"), None)
            u = ((link.get("href") or link.text or "") if link is not None else "").strip()
            title = next((c.text for c in el if isinstance(c.tag, str) and etree.QName(c).localname == "title"), "")
            text, kind = title or "", "link"
        else:
            continue
        u = urls.absolute(base, u)
        if not u or SKIP_EXT.search(urlsplit(u).path) or not allowed_host(allowed, u):
            continue
        probe = f"{text} {unquote(urlsplit(u).path)}"
        out.append((Link(u, kind, text), kind == "page" or extractor.is_relevant(probe, source)))
    # A sitemap says little about a page. Take the entries that look relevant; if none do, take them all
    # and let the page budget and the candidate filters decide.
    matched = [l for l, ok in out if ok]
    return matched if matched or kind_root not in ("urlset",) else [l for l, _ in out if not extractor.exclude_hit(l.url, source)]
