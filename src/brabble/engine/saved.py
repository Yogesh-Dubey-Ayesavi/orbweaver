"""Announcements saved by hand, for a profile's `inputs` and `discover run --input`: e-mails, feeds, pages, text, JSON lines.
Reads files only; nothing here uses the network. Yields {"title", "source", "text"}."""
import json
import re
from email import policy
from email.parser import BytesParser
from urllib.parse import parse_qs, urldefrag, urljoin, urlsplit

from lxml import etree, html

NOT_A_LEAD = re.compile("unsubscribe|manage alert|edit alert|flag as irrelevant", re.I)


def _clean(s):
    return " ".join(s.split())


def _link(href):
    """The address meant, without a search engine's redirect around it; '' when it is not a web address."""
    u = urlsplit(href)
    if u.hostname in ("google.com", "www.google.com") and u.path == "/url":
        q = parse_qs(u.query)
        href = (q.get("url") or q.get("q") or [href])[0]
    return urldefrag(href)[0] if urlsplit(href).scheme in ("http", "https") else ""


def _digest(doc):
    """An e-mail that lists several things: each link with the text around it."""
    for a in doc.xpath("//a[@href]"):
        url, caption = _link(a.get("href", "")), _clean(a.text_content())
        if not url or len(caption) < 4 or NOT_A_LEAD.search(caption):
            continue
        text = caption
        for el in a.iterancestors():
            around = _clean(" ".join(el.itertext()))
            if len(around) > 1600:
                break
            if len(around) > len(caption) + 20:
                text = around
                break
        yield {"title": caption, "source": url, "text": text}


def _page(body, base, title="", digest=False):
    doc = html.fromstring(body)
    for el in doc.xpath("//script|//style|//noscript|//form|//nav|//footer"):
        el.drop_tree()
    leads = list(_digest(doc)) if digest else []
    if leads:
        yield from leads
        return
    root = (doc.xpath("//main|//article") or [doc])[0]
    title = title or _clean(doc.xpath("string(//h1)")) or _clean(doc.xpath("string(//title)"))
    links = list(filter(None, (_link(urljoin(base, x)) for x in root.xpath(".//a/@href"))))[:200]
    yield {"title": title, "source": base, "text": "\n".join([_clean(" ".join(root.itertext())), *links])}


def load(path):
    ext = path.suffix.lower()
    if ext == ".eml":
        msg = BytesParser(policy=policy.default).parsebytes(path.read_bytes())
        part = msg.get_body(preferencelist=("html", "plain"))
        if part is None:
            return
        title = str(msg.get("Subject", ""))
        if part.get_content_type() == "text/html":
            yield from _page(part.get_content(), path.name, title, digest=True)
        else:
            yield {"title": title, "source": path.name, "text": part.get_content()}
    elif ext == ".jsonl":
        for line in path.read_text(encoding="utf-8-sig").splitlines():
            if line.strip():
                yield json.loads(line)
    elif ext in (".xml", ".atom", ".rss"):
        doc = etree.parse(str(path), etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True))
        for e in doc.xpath('//*[local-name()="item" or local-name()="entry"]'):
            def get(k, e=e):
                return e.xpath(f'string(./*[local-name()="{k}"])')
            text = get("description") or get("summary") or get("content")
            yield {"title": get("title"), "source": get("link") or e.xpath('string(./*[local-name()="link"]/@href)'),
                   "text": html.fragment_fromstring(text, create_parent=True).text_content() if text else ""}
    elif ext in (".html", ".htm"):
        yield from _page(path.read_text(encoding="utf-8"), path.name)
    elif ext == ".txt":
        text = path.read_text(encoding="utf-8-sig").strip()
        first, _, rest = text.partition("\n")
        url = first.strip() if re.fullmatch(r"https?://\S+", first.strip()) else ""
        yield {"title": None, "source": url or path.name, "text": rest if url else text}
