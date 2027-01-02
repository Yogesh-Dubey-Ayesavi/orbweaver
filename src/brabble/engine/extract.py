"""Candidates from a document: structured data first, then profile rules over visible text.

Order for one opportunity: JSON-LD, Microdata, RDFa, embedded JSON, then metadata and the
profile's selectors/XPath/regex/aliases fill whatever is still missing (a rule with
`override: true` replaces structured values). Page-level rules only apply when the page holds
exactly one opportunity, so a listing never smears one page's facts onto every item.
"""
import copy
import json
import re
from dataclasses import dataclass, field

from lxml import etree, html as lhtml

from . import match
from . import normalize as N
from . import urls
from .normalize import DEFAULT_PARSER

BLOCK = ("p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "dt", "dd",
         "header", "ul", "ol", "table", "td", "th", "blockquote", "main")
NOISE = "//script|//style|//noscript|//nav|//footer|//svg|//form|//template"
METHOD_RANK = {"jsonld": 0, "microdata": 0, "rdfa": 0, "embedded_json": 1, "learned": 1, "selector": 1, "xpath": 1, "template": 1,
               "metadata": 2, "regex": 2, "alias": 2, "map": 2, "derived": 3, "title": 3, "source": 3}
MAX_TEXT = 300_000


@dataclass
class Candidate:
    fields: dict
    evidence: dict          # prop -> {raw, method}
    source_id: str = ""
    url: str | None = None
    closed: bool = False

    def as_json(self):
        return {"fields": self.fields, "evidence": self.evidence, "source_id": self.source_id,
                "url": self.url, "closed": self.closed}


def norm_key(s):
    return re.sub(r"[^a-z0-9]", "", str(s).lower())


def _strip(s):
    return re.sub(r"^https?://schema\.org/", "", s) if isinstance(s, str) else s


def _list(v):
    return v if isinstance(v, list) else [] if v is None else [v]


CONTROL = re.compile(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]")


def visible_text(root) -> str:
    """Page text with block boundaries as newlines, minus scripts, navigation and footers."""
    root = copy.deepcopy(root)
    for el in root.xpath(NOISE):
        if el.getparent() is not None:
            el.drop_tree()
    for el in root.iter(*BLOCK):
        el.text = "\n" + CONTROL.sub("", el.text or "")         # a stray control character must not stop the page
        el.tail = "\n" + CONTROL.sub("", el.tail or "")
    text = "".join(root.itertext())[:MAX_TEXT]
    lines = (re.sub(r"[ \t\r\f\v\u00a0]+", " ", ln).strip() for ln in text.split("\n"))
    return "\n".join(ln for ln in lines if ln)


def _resolve_rdfa(nodes):
    """extruct returns RDFa as flat JSON-LD: {'@value': x} wrappers and blank-node references between nodes.
    Inline the references and drop the wrappers so it reads like nested JSON-LD."""
    nodes = [n for n in nodes if isinstance(n, dict)]
    byid = {n["@id"]: n for n in nodes if "@id" in n}
    referenced = {v["@id"] for n in nodes for vals in n.values() if isinstance(vals, list)
                  for v in vals if isinstance(v, dict) and set(v) == {"@id"}}

    def val(v, seen=()):
        if isinstance(v, list):
            vs = [val(x, seen) for x in v]
            return vs[0] if len(vs) == 1 else vs
        if isinstance(v, dict):
            if "@value" in v:
                return v["@value"]
            if set(v) == {"@id"}:
                node = byid.get(v["@id"])
                if node is not None and v["@id"] not in seen:
                    return {k: val(x, seen + (v["@id"],)) for k, x in node.items() if k != "@id"}
                return v["@id"]
            return {k: val(x, seen) for k, x in v.items()}
        return v
    return [{k: val(x, (n.get("@id"),)) for k, x in n.items() if k != "@id"} for n in nodes if n.get("@id") not in referenced]


def _mended(blob):
    """A JSON-LD block that does not parse because raw markup was pasted into its description, read without that text."""
    try:
        json.loads(blob, strict=False)
        return []                                          # sound: read already
    except ValueError:
        pass
    try:
        return json.loads(re.sub(r'"description"\s*:\s*".*?"\s*(?=,\s*"@?\w+"\s*:|\})', '"description": ""', blob, flags=re.S), strict=False)
    except ValueError:
        return []


def _parsed(blob):
    """A JSON-LD block read by itself, when no library read the page's markup first: sound or mended."""
    try:
        return json.loads(blob, strict=False)
    except ValueError:
        return _mended(blob)


def heading(root):
    """What the page is about: its first main heading, unless that shares no word with the page's own title (a login box
    comes first in the markup of some sites); then the heading that does stand in the title."""
    text = lambda e: " ".join(e.text_content().split())       # noqa: E731
    words = lambda s: set(re.findall(r"\w{3,}", s.lower()))    # noqa: E731
    title = " ".join((root.xpath("string(//meta[@property='og:title']/@content)") or root.xpath("string(//title)")).split())
    mains = [t for t in map(text, root.xpath("//h1")[:10]) if t]
    if not mains or not title:
        return mains[0] if mains else title
    fits = [t for t in mains if words(t) & words(title)]
    if fits:
        return fits[0]
    lesser = [t for t in map(text, root.xpath("//h2 | //h3 | //h4")[:40]) if len(words(t)) >= 2 and t.lower() in title.lower()]
    return max(lesser, key=len) if lesser else mains[0]


class Extractor:
    def __init__(self, profile):
        self.p = profile
        self.props = profile.schema.props
        self.keymap = {}
        for prop in self.props:
            self.keymap.setdefault(norm_key(prop), prop)
        for prop, rule in profile.rules.items():
            for a in rule.get("aliases") or []:
                self.keymap.setdefault(norm_key(a), prop)
        self.include, self.exclude = self._terms(profile.discovery["include"], profile.discovery["exclude"])
        self.tz = profile.crawl.get("default_timezone")
        self.abbr = profile.crawl.get("timezone_abbreviations")

    @staticmethod
    def _terms(include, exclude):
        # a * in a term stands for the rest of a word: '*hack*' is in PolyHacks and HackVA
        return ([re.compile(r"\b" + re.escape(t).replace(r"\*", r"\w*") + r"s?\b", re.I) for t in include],
                [re.compile(re.escape(t), re.I) for t in exclude])

    def terms(self, source=None):
        """Include/exclude patterns, with a source's own lists replacing the profile's."""
        if source and ("include" in source or "exclude" in source):
            return self._terms(source.get("include", self.p.discovery["include"]),
                               source.get("exclude", self.p.discovery["exclude"]))
        return self.include, self.exclude

    # ---- entry points ------------------------------------------------------
    def from_document(self, doc, source=None) -> list[Candidate]:
        ctype = doc.content_type.lower()
        text = doc.body.decode("utf-8", "replace")
        if "html" not in ctype and not re.match(r"\s*<(!doctype|html)", text[:200], re.I):
            return self.from_text(doc.final_url, None, text, source)   # plain text and unknown textual types
        return self._from_html(doc, text, source)

    def from_text(self, source_url, title, text, source=None) -> list[Candidate]:
        """A saved announcement, e-mail or note: one lead, filled by the profile's text rules."""
        text = text[:MAX_TEXT]
        title = title or next((ln.strip() for ln in text.splitlines() if ln.strip()), None)
        ctx = N.Ctx(source_url if str(source_url).startswith("http") else None, self.tz, self.abbr)
        raw = {self.p.name_field: (title, "title")}
        if "url" in self.props and str(source_url).startswith("http"):
            raw["url"] = (source_url, "source")
        cand = self._apply_rules(raw, None, text, ctx, source, single=True, structured=False)
        out = self._finish([cand] if cand else [], text[:400], source_url, source, structured=False)
        for c in out:
            c.source_id = f"file:{source_url}#{self._slug(c)}" if not str(source_url).startswith("http") \
                else f"doc:{urls.url_key(source_url)}"
        return out

    # ---- html --------------------------------------------------------------
    def _from_html(self, doc, text, source):
        base = doc.final_url or doc.url
        try:
            root = lhtml.fromstring(text)
            root.make_links_absolute(base, handle_failures="ignore")
        except (etree.ParserError, ValueError):
            return []
        ctx = N.Ctx(base, self.tz, self.abbr)
        item_sel = (source or {}).get("item_selector") or self.p.discovery.get("item_selector")
        structured = [] if item_sel else self._structured(text, base, root)
        page_text = visible_text(root)
        cands = []
        if structured:
            single = len(structured) == 1
            for method, item in structured:
                raw = {k: (v, method) for k, v in self._map_item(item).items()}
                if single and "url" in self.props and "url" not in raw:
                    raw["url"] = (base, "source")      # the page itself, so a rule can read the id out of its URL
                c = self._apply_rules(raw, root if single else None, page_text if single else None, ctx, source,
                                      single=single, structured=True, item=item)
                if c:
                    cands.append(c)
        elif item_sel:    # an explicit item selector wins over whatever structured data the page also carries
            for el in root.cssselect(item_sel)[:300]:
                c = self._apply_rules({}, el, visible_text(el), ctx, source, single=False, structured=False)
                if c:
                    cands.append(c)
        else:
            raw = self._page_meta(root, base)
            if "url" in self.props and "url" not in raw:
                raw["url"] = (base, "source")
            c = self._apply_rules(raw, root, page_text, ctx, source, single=True, structured=False)
            if c:
                cands.append(c)
        headline = " ".join(root.xpath("string(//h1)").split()) + " " + page_text[:400]
        out = self._finish(cands, headline, doc.url_key, source, structured=bool(structured))
        single = len(out) == 1
        for c in out:
            stable = self._stable_key(c.fields)
            c.source_id = f"{urls.host(doc.url)}|key:{stable}" if stable else (
                f"doc:{doc.url_key}" if single else f"doc:{doc.url_key}#{self._slug(c)}")
            if "url" in self.props and "url" not in c.fields and single:
                c.fields["url"], c.evidence["url"] = urls.url_key(base), {"raw": base, "method": "source"}
        return out

    def _stable_key(self, fields):
        """A source's own id for a listing: the profile's first strong key that is not made of URLs
        (an owner plus its own id). It survives a URL change and never mixes two employers."""
        for key_fields in self.p.dedup["strong_keys"]:
            if all(self.props[f].kind != "url" for f in key_fields):
                kv = match.strong_key_value(self.p, key_fields, fields)
                if kv:
                    return kv
        return None

    def _slug(self, c):
        return re.sub(r"[^a-z0-9]+", "-", N.label(c.fields.get(self.p.name_field)).lower()).strip("-")[:60]

    def _page_meta(self, root, base):
        raw = {}
        name = heading(root)
        if name:
            raw[self.p.name_field] = (re.split(r"\s+[|–—]\s+", name)[0], "title")
        desc = root.xpath("string(//meta[@name='description']/@content)") or root.xpath(
            "string(//meta[@property='og:description']/@content)")
        if desc.strip() and "description" in self.props:
            raw["description"] = (desc, "metadata")
        canon = root.xpath("string(//link[@rel='canonical']/@href)") or root.xpath("string(//meta[@property='og:url']/@content)")
        if canon and "url" in self.props:
            raw["url"] = (canon, "metadata")
        return raw

    # ---- structured data ----------------------------------------------------
    def _structured(self, text, base, root):
        found, read = [], True
        try:
            import extruct
            data = extruct.extract(text, base_url=base, syntaxes=["json-ld", "microdata", "rdfa"],
                                   uniform=True, errors="ignore")
        except ImportError:     # without the library JSON-LD is still read below, block by block; never silently lost
            data, read = {}, False
        except Exception:  # noqa: BLE001 - a malformed block must not hide the rest of the page
            data, read = {}, False
        for syntax, method in (("json-ld", "jsonld"), ("microdata", "microdata"), ("rdfa", "rdfa")):
            nodes = data.get(syntax) or []
            for item in self._walk(_resolve_rdfa(nodes) if syntax == "rdfa" else nodes):
                found.append((method, item))
        for blob in root.xpath("//script[contains(@type, 'ld+json')]/text()")[:30]:
            for item in self._walk(_mended(blob) if read else _parsed(blob)):   # markup its own site wrote wrongly
                found.append(("jsonld", item))
        for blob in root.xpath("//script[@type='application/json' or @id='__NEXT_DATA__']/text()")[:10]:
            if len(blob) > 3_000_000:
                continue
            try:
                for item in self._walk(json.loads(blob), embedded=True):
                    found.append(("embedded_json", item))
            except ValueError:
                continue
        seen, out = set(), []
        for method, item in found:     # the same opportunity in two syntaxes counts once
            raw = self._map_item(item)
            sig = (N.label(raw.get(self.p.name_field)), N.label(raw.get("startDate")))
            if sig not in seen:
                seen.add(sig)
                out.append((method, item))
        return out[:200]

    def _walk(self, obj, embedded=False):
        if isinstance(obj, list):
            for x in obj:
                yield from self._walk(x, embedded)
        elif isinstance(obj, dict):
            if self._is_candidate(obj, embedded):
                yield obj
                return
            for v in obj.values():
                if isinstance(v, (dict, list)):
                    yield from self._walk(v, embedded)

    def _is_candidate(self, d, embedded):
        mapped = self._map_item(d)
        if len(mapped) < 2:
            return False
        types = {_strip(t) for t in _list(d.get("@type"))}
        if types:
            return bool(types & self.p.schema.type_names)
        if self.p.schema.source.startswith("file:"):      # no @type to go on: it must carry what the schema requires
            need = set(self.p.schema.required) or {self.p.name_field}
            return need <= set(mapped) and self.p.name_field in mapped
        if embedded:    # app state, not markup: a name and at least two other recognized fields
            return self.p.name_field in mapped and len(mapped) >= 3
        return False

    def _map_item(self, d):
        out, typed = {}, "@type" in d
        for k, v in d.items():
            prop = self.keymap.get(norm_key(_strip(k)))
            if prop and self.props[prop].stated and not typed:       # app state uses the same words for other things
                continue
            if prop and v not in (None, "", [], {}) and (prop not in out or _strip(k) == prop):
                out[prop] = v
        if typed:
            self._implied(d, out)
        return out

    def _implied(self, d, out):
        """What markup says by its type and by its kinds of place."""
        kind = next((t for t in map(_strip, _list(d["@type"])) if t in self.p.schema.type_names and t != "Event"), None)
        if kind and "additionalType" in self.props:
            out.setdefault("additionalType", kind)
        if "eventAttendanceMode" in self.props and "eventAttendanceMode" not in out:
            kinds = {"Virtual" in str(x.get("@type")) for x in _list(d.get("location")) if isinstance(x, dict) and x.get("@type")}
            if True in kinds:
                out["eventAttendanceMode"] = "MixedEventAttendanceMode" if False in kinds else "OnlineEventAttendanceMode"

    # ---- rules ----------------------------------------------------------------
    def _apply_rules(self, raw, root, text, ctx, source, single, structured, item=None):
        """Combine structured/meta values with profile rules, normalize, and build a Candidate."""
        raw = dict(raw)
        fields, evidence = {}, {}
        for prop, spec in self.props.items():
            rule = self.p.rule_for(prop, source)
            have = raw.get(prop)
            value, method, rawv = None, None, None
            if have is not None:
                rawv, method = have
                value = N.normalize_value(spec, rawv, ctx)
            if rule and (value is None or rule.get("override")) and (text is not None or root is not None or item):
                r = self._run_rule(prop, spec, rule, root, text, ctx, fields, item)
                if r:
                    value, rawv, method = r
            if value is not None:
                fields[prop] = value
                evidence[prop] = {"raw": rawv if isinstance(rawv, (str, int, float, bool, dict, list)) else str(rawv),
                                  "method": method}
        if not fields:
            return None
        if not structured:
            # Unstructured pages need labelled facts (an alias, selector or XPath hit) as proof they describe
            # one opportunity. A name alone is a page title; a keyword match in a link list is not a fact.
            labelled = [k for k, e in evidence.items() if k not in (self.p.name_field, "url", "description")
                        and e["method"] in ("alias", "selector", "xpath", "template", "regex")]
            dated = any(self.props[k].kind in ("date", "datetime") for k in labelled)
            if self.p.name_field not in fields or not (dated or len(labelled) >= 2):
                return None
        return Candidate(fields, evidence, url=fields.get("url"))

    def _run_rule(self, prop, spec, rule, root, text, ctx, fields_so_far, item=None):
        parser_name = rule.get("parser") or DEFAULT_PARSER[spec.kind]
        parse = N.PARSERS[parser_name]
        texts = []   # (text, method)
        attr = rule.get("attribute")
        if root is not None:
            for sel in rule.get("selectors") or []:
                try:
                    els = root.cssselect(sel)
                except Exception:  # noqa: BLE001
                    els = []
                texts += [(self._el_text(e, attr), "selector") for e in els[:5]]
            for xp in _list(rule.get("xpath")):
                try:
                    res = root.xpath(xp)
                except etree.XPathError:
                    res = []
                res = res if isinstance(res, list) else [res]
                texts += [((self._el_text(e, attr) if hasattr(e, "tag") else str(e)), "xpath") for e in res[:5]]
        if rule.get("template") and isinstance(item, dict):
            filled = self._fill(rule["template"], item)
            if filled:
                texts.append((filled, "template"))
        from_texts = [N.label(fields_so_far[f]) for f in _list(rule.get("from")) if fields_so_far.get(f) is not None]
        if from_texts and not rule.get("regex") and not rule.get("map"):
            texts = [(t, "derived") for t in from_texts] + texts
        if rule.get("regex"):
            # a regex reads from the other field, else from what the selectors found, else from the page text;
            # when it is given, only what it captures counts (the raw selector text is not a fallback)
            hays = from_texts or [t for t, _ in texts] or ([text] if text else [])
            how = "derived" if from_texts else "regex"      # derived: read off another field, not off the page
            texts = []
            for rx in _list(rule.get("regex")):
                for hay in hays:
                    m = re.search(rx, hay, re.I | re.M)
                    if m:
                        texts.append(((m.group(1) if m.groups() else m.group(0)), how))
                        break
        if rule.get("map"):
            sel_texts = [t for t, _ in texts]
            hay = from_texts + sel_texts + ([text] if text and not sel_texts and not rule.get("means") else [])
            if text and rule.get("means"):         # one word somewhere on a page proves nothing: only what stands beside the label
                hay += [m[1] for a in rule.get("aliases") or [] for m in re.finditer(rf"(?im)^{re.escape(a)}\s*(?:[:：]|\n)\s*([^\n]{{1,80}})", text)]
            for h in hay:
                for pattern, value in rule["map"].items():
                    if re.search(pattern, h or "", re.I):
                        v = N.normalize_value(spec, value, ctx)
                        if v is not None:
                            return v, h[:120], "map"
            return None
        if text:
            for alias in rule.get("aliases") or []:
                for m in re.finditer(rf"(?im)(?:^|[\s(,;])({re.escape(alias)})\b\s*(?:[:：=\-–—]|\bis\b|\bof\b|\bon\b)?\s*([^\n]{{1,160}})", text):
                    if parser_name == "text" and not re.match(r"\s*(?:[:：=\-–—]|\n|is\b|of\b|on\b)", text[m.end(1):m.end(1) + 12]):
                        continue      # the word in passing ('check dates and <label> there'), not a label with its value
                    if parser_name == "text" and text[m.end(1):m.end(1) + 12].lstrip(" \t")[:1] == "\n" and text[text.rfind("\n", 0, m.start(1)) + 1:m.start(1)].strip():
                        continue      # the last word of a line ('In stock') is not the label of the next one
                    if parser_name == "text" and not re.match(r"[\w(\"'₹$€£+]", m.group(2)):
                        continue
                    if parser_name == "integer" and not re.match(r"\W{0,3}\d{1,3}(?![\d,.]*\d|\s?[-–]?\s?(?:hours?|hrs?|days?|k|%)\b)", m.group(2)):
                        continue      # the number must be the label's own, not one further on in the sentence
                    texts.append((m.group(2), "alias"))
        for t, method in texts:
            if not t or (method == "alias" and parser_name == "text" and len(t.strip()) > 100):
                continue      # a long sentence that merely contains the label is prose, not its value
            v = parse(t, ctx)
            if v is not None and spec.enum:
                v = next((e for e in spec.enum if str(e).lower() == str(v).lower()), None)
            if v is not None:
                return v, t.strip()[:200], method
        return None

    @staticmethod
    def _fill(template, item):
        """'https://{slug}.example/' from a raw JSON item. A missing key means no value, never a guess."""
        def get(path):
            v = item
            for part in path.split("."):
                v = v.get(part) if isinstance(v, dict) else None
            return v
        missing = []

        def sub(m):
            v = get(m.group(1))
            if v in (None, "", [], {}):
                missing.append(m.group(1))
            return str(v)
        out = re.sub(r"\{([A-Za-z0-9_.-]+)\}", sub, template)
        return None if missing else out

    @staticmethod
    def _el_text(el, attr):
        return (el.get(attr) or "") if attr else " ".join(el.text_content().split())

    # ---- include / exclude ---------------------------------------------------
    def _finish(self, cands, headline, where, source, structured):
        include, exclude = self.terms(source)
        out = []
        for c in cands:
            label = N.label(c.fields.get(self.p.name_field))
            blob = f"{label} {N.label(c.fields.get('description'))[:300]} {headline}"
            if include and not any(rx.search(blob) for rx in include):
                continue
            if any(rx.search(label) for rx in exclude):
                continue
            c.closed = any(rx.search(headline) for rx in exclude)
            out.append(c)
        return out

    def exclude_hit(self, text, source=None) -> bool:
        return any(rx.search(text) for rx in self.terms(source)[1])

    def is_relevant(self, text, source=None) -> bool:
        include, exclude = self.terms(source)
        return (not include or any(rx.search(text) for rx in include)) and not any(rx.search(text) for rx in exclude)
