"""Find the repeated records in any page or JSON response, and work out what each column means.

Nothing here knows a site. A listing, whatever serves it, is a table: the same kind of record
repeated. `record_sets` finds such tables in JSON (an API response, state embedded in a page) and in
HTML (a block that repeats). `match_columns` then maps the columns onto the profile's schema using
two independent signals that must both agree: what the column is called (key words from the profile)
and what its values look like (dates, links, money, one of an enum's values).
"""
import html as _html
import json
import re
import statistics
import threading
from collections import Counter, defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timezone
from urllib.parse import urlsplit

from lxml import etree, html as lhtml

from . import normalize as N
from . import urls

MAX_ITEMS = 400
MAX_COUNT = 10                  # more rounds or stages than this is a misreading
SAMPLE = 40
CAMEL = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
FILLER = {"name", "title", "value", "label", "text", "data", "attributes", "node", "source", "item", "content", "rendered"}
IMAGE = re.compile(r"\.(?:png|jpe?g|gif|webp|svg|ico|avif)(?:$|\?)|(?:/|%2F)(?:image|photo|avatar)s?(?:/|%2F)|^https?://(?:img|images?)\d*\.", re.I)      # also an image server's address
TAGS = re.compile(r"<[a-zA-Z/!][^>]*>")
OPAQUE = re.compile(r"^(?=.*\d)[0-9a-f-]{16,}$", re.I)          # an id or hash, never a fact


@dataclass
class RecordSet:
    path: str                          # where the records sit: a dotted JSON path, or an XPath for HTML
    items: list                        # raw records (dicts, or lxml elements for HTML)
    rows: list = field(default_factory=list)       # flattened: [{column path: value}]
    kind: str = "json"                 # json | html
    blob: int = 0                      # which embedded JSON block of the page it came from


# ---- JSON --------------------------------------------------------------------------------------
def _text(v):
    if isinstance(v, str) and "<" in v and TAGS.search(v):
        v = TAGS.sub(" ", v)
    return N.clean(v) if isinstance(v, str) else v


def flatten(obj, prefix="", depth=0, out=None):
    """One record as {dotted path: scalar, or list of scalars}. An amount next to its currency is joined to it."""
    out = {} if out is None else out
    if depth > 5 or len(out) > 400:
        return out
    if isinstance(obj, dict):
        cur = next((str(v) for k, v in obj.items() if isinstance(v, str) and "currency" in k.lower()
                    and re.fullmatch(r"[A-Z]{3}", v)), None)
        gift = any(k.lower().endswith("type") and str(v).lower() in ("kind", "in kind", "in-kind", "in_kind") for k, v in obj.items())
        for k, v in obj.items():
            p = f"{prefix}.{k}" if prefix else str(k)
            if gift and cur and isinstance(v, (int, float)) and not isinstance(v, bool):
                continue                                    # what a gift is worth is not money paid out
            if cur and isinstance(v, (int, float)) and not isinstance(v, bool) and v and not k.lower().endswith("id"):
                out[p] = f"{cur} {v}"
            else:
                flatten(v, p, depth + 1, out)
    elif isinstance(obj, list):
        if all(not isinstance(x, (dict, list)) for x in obj):
            vals = [_text(x) for x in obj if x not in (None, "")]
            if vals:
                out[prefix + "[]"] = vals[:50]
        else:
            merged = defaultdict(list)
            for x in obj[:30]:
                for k, v in flatten(x, "", depth + 1).items():
                    merged[k] += v if isinstance(v, list) else [v]
            for k, v in merged.items():
                out[f"{prefix}[].{k}"] = v[:50]
    elif isinstance(obj, str) and obj[:1] in "{[" and len(obj) < 20000:      # JSON kept as a string
        try:
            flatten(json.loads(obj), prefix, depth + 1, out)
        except ValueError:
            out[prefix] = _text(obj)
    elif obj not in (None, ""):
        out[prefix] = _text(obj)
    return out


def json_record_sets(obj, min_items=2):
    """Every array (or id-keyed map) of objects in a JSON value, largest first."""
    found = []

    def walk(o, path, depth):
        if depth > 12:
            return
        if isinstance(o, list):
            dicts = [x for x in o if isinstance(x, dict)]
            if len(dicts) >= min_items and len(dicts) >= 0.8 * len(o) and len(flatten(dicts[0])) >= 3:
                found.append(RecordSet(path, dicts[:MAX_ITEMS]))
            if len(dicts) < min_items or len(dicts) < 0.8 * len(o):
                for i, x in enumerate(o[:8]):
                    if isinstance(x, (dict, list)):
                        walk(x, f"{path}[{i}]", depth + 1)
        elif isinstance(o, dict):
            vals = list(o.values())
            if len(vals) >= max(min_items, 3) and all(isinstance(v, dict) and len(v) >= 3 for v in vals):
                common = set.intersection(*(set(v) for v in vals[:20]))
                if len(common) >= 3:                                   # {"id1": {...}, "id2": {...}}
                    found.append(RecordSet(path + ".*", vals[:MAX_ITEMS]))
            for k, v in o.items():
                if isinstance(v, (dict, list)):
                    walk(v, f"{path}.{k}" if path else str(k), depth + 1)
    walk(obj, "", 0)
    for rs in found:
        rs.rows = [flatten(x) for x in rs.items]
    return sorted(found, key=lambda r: -len(r.items))


def at_path(obj, path):
    """The records at a path returned by json_record_sets, or [] when the shape changed."""
    for part in re.findall(r"[^.\[\]]+|\[\d+\]", path):
        if part == "*":
            return [x for x in obj.values() if isinstance(x, dict)] if isinstance(obj, dict) else []
        if re.fullmatch(r"\[\d+\]", part):          # a key may hold brackets too: 'filters[jobs_]'
            i = int(part[1:-1])
            obj = obj[i] if isinstance(obj, list) and len(obj) > i else None
        else:
            obj = obj.get(part) if isinstance(obj, dict) else None
        if obj is None:
            return []
    return [x for x in obj if isinstance(x, dict)] if isinstance(obj, list) else []


def embedded_json(page_html):
    """JSON a page carries for its own scripts: state tags, framework payloads, data attributes, assignments."""
    blobs = []
    try:
        root = lhtml.fromstring(page_html)
    except (etree.ParserError, ValueError):
        return blobs
    ld = []
    for s in root.xpath("//script[@type='application/ld+json']"):
        try:
            v = json.loads(s.text or "")
        except ValueError:
            continue
        for x in v if isinstance(v, list) else [v]:
            ld += x["@graph"] if isinstance(x, dict) and isinstance(x.get("@graph"), list) else [x]
    if ld:
        blobs.append(ld)
    flight = []
    dec = json.JSONDecoder()
    for s in root.xpath("//script[not(@src)]"):
        t = s.text or ""
        if len(t) < 40 or (s.get("type") or "").lower() == "application/ld+json":
            continue
        pushed = re.findall(r"self\.__next_f\.push\(\[1,(\"(?:[^\"\\]|\\.)*\")\]\)", t)
        if pushed:
            for p in pushed:
                try:
                    flight.append(json.loads(p))
                except ValueError:
                    pass
            continue
        if t.lstrip()[:1] in "{[":
            try:
                blobs.append(json.loads(t))
                continue
            except ValueError:
                pass
        for m in list(re.finditer(r"=\s*(?=[\[{]\s*[\"{\[])", t))[:12]:
            try:
                v, _ = dec.raw_decode(t[m.end():])
                if isinstance(v, (dict, list)) and len(v):
                    blobs.append(v)
            except ValueError:
                continue
    if flight:
        rows = []
        for line in "".join(flight).split("\n"):
            m = re.match(r"^[0-9a-f]+:(?=[\[{])", line)
            if m:
                try:
                    rows.append(json.loads(line[m.end():]))
                except ValueError:
                    continue
        blobs += rows
    for el in root.xpath("//*[@*[string-length() > 400]]")[:20]:
        for v in el.attrib.values():
            if len(v) > 400 and v.lstrip()[:1] in "{[":
                try:
                    blobs.append(json.loads(v))
                except ValueError:
                    continue
    return blobs


# ---- HTML --------------------------------------------------------------------------------------
def _sig(el):
    cls = " ".join(sorted(c for c in (el.get("class") or "").split() if not re.search(r"\d{3,}|active|first|last|odd|even", c))[:4])
    return f"{el.tag}.{cls}"


def _token(el):
    """A short stable name for an element inside a record, used as its column key."""
    cls = next((c for c in (el.get("class") or "").split() if re.fullmatch(r"[A-Za-z][A-Za-z_-]{2,40}", c)), "")
    return f"{el.tag}:{cls}" if cls else str(el.tag)


def element_row(el, base):
    """One HTML block as columns: text leaves and links, keyed by where they sit in the block."""
    row, counts = {}, Counter()

    def put(key, v):
        if v in (None, ""):
            return
        counts[key] += 1
        row[key if counts[key] == 1 else f"{key}#{counts[key]}"] = v

    def walk(e, path):
        if not isinstance(e.tag, str) or e.tag in ("script", "style", "svg", "noscript"):
            return
        here = f"{path}/{_token(e)}"
        if e.tag == "a" and e.get("href"):
            put(f"{here}@href", urls.absolute(base, e.get("href")))
        for attr in ("datetime", "content", "title", "aria-label"):
            if e.get(attr) and (attr in ("datetime", "content") or not (e.text_content() or "").strip()):
                put(f"{here}@{attr}", N.clean(e.get(attr)))
        own, full = N.clean(e.text or ""), N.clean(e.get("title") or "")
        if own.endswith(("...", "…")) and len(full) > len(own) - 3 and full.startswith(own.rstrip(".… ")):
            own = full                       # cut short to fit the card; the whole of it is in the tooltip
        if own:
            put(here, own[:600])
        for ch in e:
            walk(ch, here)
            tail = N.clean(ch.tail or "")
            if tail:
                put(here, tail[:600])
    if el.tag == "a" and el.get("href"):
        put("self@href", urls.absolute(base, el.get("href")))
    for e in ([el] if not len(el) else el):
        walk(e, "")
    return row


def html_record_sets(page_html, base, min_items=3):
    """Blocks that repeat under one parent, each holding a link or a heading."""
    try:
        root = lhtml.fromstring(page_html)
    except (etree.ParserError, ValueError):
        return []
    for bad in root.xpath("//nav|//footer|//header[ancestor::body and not(ancestor::article)]|//script|//style|//svg|//noscript"):
        if bad.getparent() is not None:
            bad.drop_tree()
    groups = defaultdict(list)
    for parent in root.iter():
        if not isinstance(parent.tag, str) or len(parent) < min_items:
            continue
        sigs = Counter(_sig(c) for c in parent if isinstance(c.tag, str))
        for sig, n in sigs.items():
            if n >= min_items and sig.split(".")[0] not in ("option", "br", "path", "p", "td", "th", "span"):
                groups[(_xp(parent), sig)] += [c for c in parent if isinstance(c.tag, str) and _sig(c) == sig]
    out = []
    for (pxp, sig), els in groups.items():
        els = els[:MAX_ITEMS]
        sizes = [len(" ".join(e.text_content().split())) for e in els[:SAMPLE]]
        linked = sum(1 for e in els[:SAMPLE] if e.tag == "a" or e.xpath(".//a[@href]"))
        if statistics.median(sizes) < 15 or statistics.median(sizes) > 6000 or linked < 0.6 * min(len(els), SAMPLE):
            continue
        rs = RecordSet(json.dumps([pxp, sig]), els, kind="html")
        rs.rows = [element_row(e, base) for e in els]
        out.append(rs)
    return sorted(out, key=lambda r: -len(r.items))


def _xp(el):
    """A path to a container that survives small layout changes: its id, else tag and class per level."""
    parts = []
    while el is not None and isinstance(el.tag, str) and el.tag not in ("html",):
        if el.get("id") and not re.search(r"\d{3,}|[-_]\d+$", el.get("id")):      # row-1, row-2: parts of one grid
            parts.append(f"//*[@id={json.dumps(el.get('id'))}]")
            return "/".join([parts[-1]] + parts[-2::-1]) if len(parts) > 1 else parts[0]
        parts.append(f"{_sig(el)}")
        el = el.getparent()
    return "/".join(reversed(parts))


def html_at(page_html, base, path):
    """Records of a learned HTML block, matched by container and block signature, then by signature alone."""
    pxp, sig = json.loads(path)
    sets = html_record_sets(page_html, base, min_items=1)
    best = [rs for rs in sets if json.loads(rs.path) == [pxp, sig]] or [rs for rs in sets if json.loads(rs.path)[1] == sig]
    return best[0].rows if best else []


# ---- what each column means ----------------------------------------------------------------------
def tokens(s):
    s = CAMEL.sub(" ", str(s))
    out = []
    for t in re.split(r"[^A-Za-z0-9]+", s):
        t = t.lower()
        if t and not t.isdigit():
            out.append(t[:-1] if len(t) > 3 and t.endswith("s") and not t.endswith("ss") else t)
    return out


def _f1(a, b):
    a, b = set(a), set(b)
    hit = len(a & b)
    if hit and a & b <= FILLER and not b <= FILLER:       # 'award name' is not a 'filter name'
        return 0.0
    return 0.0 if not hit else 2 * hit / (len(a) + len(b))


def _epoch(v):
    if isinstance(v, bool) or not isinstance(v, (int, float)):
        return None
    v = v / 1000 if v > 1e11 else v
    return datetime.fromtimestamp(v, timezone.utc).isoformat() if 1.4e9 < v < 2.2e9 else None


def as_datetime(v, ctx=None, end=False):
    """A date from an ISO string, an epoch number, a free-text date, or one side of a date range."""
    if isinstance(v, list):
        v = v[0] if v else None
    e = _epoch(v)
    if e:
        return e
    if not isinstance(v, str) or not re.search(r"\d", v) or len(v) > 200:
        return None
    start, stop = N.date_range(v) if not re.match(r"^\d{4}-\d\d-\d\d[T ]\d", v) else (None, None)
    if stop:
        return stop if end else start
    s = re.sub(r"^(\d{4}-\d\d-\d\d) (?=\d)", r"\1T", v)
    try:
        return N._iso_utc(datetime.fromisoformat(s.replace("Z", "+00:00")), ctx.tz if ctx else None) if len(s) > 10 else N.p_date(s)
    except ValueError:
        return N.p_datetime(v, ctx)


def money(v):
    """One amount from a column. A list of amounts in one currency (ranked awards) is summed."""
    vals = v if isinstance(v, list) else [v]
    got = []
    for x in vals:
        m = re.search(r"\d", str(x)) and N.p_money(re.sub(r"(?<=\d) (?=\d{3}\b)", ",", re.sub(r"([$₹€£])\s+", r"\1", str(x))))
        if m and not m.endswith(" 0"):
            got.append(m.split(" "))
    if not got or len({c for c, _ in got}) > 1:
        return None
    total = round(sum(float(n) for _, n in got), 2)
    return f"{got[0][0]} {int(total) if total == int(total) else total}"


def enum_value(col, v, rule, spec):
    """Read an enum value from a flag or a label using the profile's `map` patterns.
    A true flag speaks with its name (virtual: true). A false flag only counts for an explicit 'name=False' rule."""
    if isinstance(v, list):
        v = " ".join(map(str, v))
    name = " ".join(tokens(col.rsplit(".", 1)[-1]))
    flag = v if isinstance(v, bool) else {"true": True, "false": False}.get(str(v).lower())
    for pattern, target in (rule.get("map") or {}).items():
        if flag is False:
            hit = "=" in pattern and re.search(pattern, f"{name.replace(' ', '_')}=False", re.I)
        elif flag is True:
            hit = re.search(pattern, f"{name.replace(' ', '_')}=True", re.I) or re.search(pattern, name, re.I)
        else:
            hit = len(str(v)) <= 60 and "=" not in pattern and re.search(pattern, str(v), re.I)
        if hit:
            return next((e for e in spec.enum if e == target), None)
    return None


def _labels(rows):
    """Template text: a column that says the same thing in nearly every record is a label for the next one."""
    cols = Counter(k for r in rows for k in r)
    if len(rows) < 3 or not any("/" in c for c in cols):      # only HTML has label text
        return {}
    const = {}
    for c, n in cols.items():
        vals = Counter(str(r[c]) for r in rows if c in r)
        top, k = vals.most_common(1)[0]
        if n >= 0.5 * len(rows) and k >= 0.8 * n and len(top) <= 40 and re.search(r"[A-Za-z]{3}", top):
            const[c] = top
    out = {}
    for r in rows[:SAMPLE]:
        keys = list(r)
        for a, b in zip(keys, keys[1:]):
            if a in const and b not in const:
                out.setdefault(b, const[a])
    return out


CLOSE, CLEARLY = 0.70, 0.04      # measured on 62 names sites use: 19 of 40 told, one wrong
_MEANING = threading.Lock()


class Semantics:
    """The profile's vocabulary: for each schema property, the words it goes by and the shape of its values."""
    def __init__(self, profile):
        self.p, self.hints, self.block = profile, {}, {}
        for prop, spec in profile.schema.props.items():
            rule = profile.rules.get(prop) or {}
            words = [] if spec.stated else [prop] + list(rule.get("keys") or []) + list(rule.get("aliases") or [])
            self.hints[prop] = [tokens(w) for w in words]
            self.block[prop] = {t for w in rule.get("not_keys") or [] for t in tokens(w)}
        self.means = {p: f"{p.replace('_', ' ')}: {r['means']}" for p, r in profile.rules.items() if r.get("means") and p != profile.name_field}
        self._seen = {}

    def guess(self, names):
        """{name a site gives a fact: the property described that way}, told by meaning; only where one property is
        clearly closest. A name that fits nothing well is left out: no value is better than the wrong one."""
        todo = [n for n in dict.fromkeys(names) if n and n not in self._seen] if self.means else []
        if todo:
            from .kinds import Reader
            with _MEANING:
                props = list(self.means)
                if not hasattr(self, "_at"):
                    self._at = Reader.get(self.p).points(list(self.means.values()))
                for n, near in zip(todo, Reader.get(self.p).points(todo) @ self._at.T):
                    order = near.argsort()[::-1]
                    sure = near[order[0]] >= CLOSE and (len(order) < 2 or near[order[0]] - near[order[1]] >= CLEARLY)
                    self._seen[n] = props[order[0]] if sure else None
        return {n: self._seen[n] for n in names if self._seen.get(n)}

    def barred(self, prop, col):
        """The profile's `not_keys` rule this column out, by its last two steps ('organizer.url')."""
        parts = [p for p in re.split(r"[./]", re.sub(r"\[\]|#\d+", "", col)) if p][-2:]
        rule = self.p.rules.get(prop) or {}
        if col in rule.get("columns", ()):                  # learned from a person's corrections: before any rule about names
            return False
        if col in rule.get("not_columns", ()):
            return True
        must = rule.get("must_say")
        if must and col and not any(w in "".join(parts).lower().replace("_", "") for w in must):
            return True
        return bool(self.block[prop] & {t for p in parts for t in tokens(p.split(":")[-1])})

    def name_score(self, prop, col, label=None):
        rule = self.p.rules.get(prop) or {}
        if col in rule.get("columns", ()):
            return 2.0
        if col in rule.get("not_columns", ()):
            return 0.0
        parts = [p for p in re.split(r"[./]", re.sub(r"\[\]|#\d+", "", col)) if p]
        last = tokens(parts[-1].split(":")[-1]) if parts else []
        if self.barred(prop, col) and not label:
            return 0.0
        two = [t for t in (tokens(parts[-2].split(":")[-1]) if len(parts) > 1 else []) if t not in FILLER] + last
        if len(parts) > 1 and all(t in FILLER for t in last):
            two = [t for t in two if t not in FILLER] or two        # organisation.name is the organisation
        pool = [last, two] + ([tokens(label)] if label else [])
        if self.block[prop] & set(last + two + (tokens(label) if label else [])):
            return 0.0
        best = 0.0
        for i, toks in enumerate(pool):
            for h in self.hints[prop]:
                best = max(best, _f1(toks, h) * (1.0 if i != 1 else 0.97))
        return max(0.0, best - 0.04 * max(0, len(parts) - 2))      # deeper means more likely about something else

    def value(self, prop, col, v, ctx, transform=None):
        spec = self.p.schema.props[prop]
        rule = self.p.rules.get(prop) or {}
        if v in (None, "", [], "None"):
            return None
        if transform and transform.startswith("template:"):
            return None
        if spec.enum:
            return enum_value(col, v, rule, spec)
        if spec.kind in ("date", "datetime"):
            d = as_datetime(v, ctx, end=transform == "range_end")
            return d[:10] if d and spec.kind == "date" else d
        if rule.get("parser") == "money":
            return money(v)
        if spec.kind == "url":
            v = v[0] if isinstance(v, list) else v
            if isinstance(v, str) and re.match(r"/[\w-]", v) and ctx and ctx.base_url:
                v = urls.absolute(ctx.base_url, v)
            return N._keep_url(v) if isinstance(v, str) and re.match(r"https?://\S+$", v) and not IMAGE.search(v) else None
        if spec.kind in ("number", "integer"):
            n = N.PARSERS[spec.kind](v)
            counts = (rule.get("say") or {}).get("as") == "count"        # a handful of things: 100000 rounds is a misreading
            return None if counts and n is not None and not 0 < n <= MAX_COUNT else n
        if spec.kind == "boolean":
            return v if isinstance(v, bool) else N.p_boolean(v)
        if spec.kind == "list":
            items = [str(x) for x in (v if isinstance(v, list) else N.p_list(v) or []) if not isinstance(x, bool)]
            return list(dict.fromkeys(x for x in items if not OPAQUE.match(x) and re.search(r"[^\W\d]{2}", x) and len(x) <= 60))[:20] or None
        if isinstance(v, bool):
            return None
        s = ", ".join(dict.fromkeys(str(x) for x in v if not isinstance(x, bool)))[:300] if isinstance(v, list) else N.clean(v)
        told = transform == "told" or col in rule.get("columns", ()) or (col == prop and rule.get("labels"))      # a person says it stands here
        if told and re.search(r"\w", s):
            return s[:4000] if prop == "description" else s[:300]
        if not re.search(r"\w", s) or OPAQUE.match(s) or re.match(r"https?://\S+$", s) or re.match(r"^\d{4}-\d\d-\d\d", s):
            return None
        return s[:4000] if prop == "description" else s[:300]

    def type_score(self, prop, col, vals, ctx):
        if self.p.schema.props[prop].kind in ("text", "list", "object") and (self.p.rules.get(prop) or {}).get("parser") != "money" \
                and prop != "description" and sum(1 for v in vals if money(v)) >= 0.2 * len(vals):
            return 0.0, []
        ok = [x for x in (self.value(prop, col, v, ctx) for v in vals) if x is not None]
        return len(ok) / len(vals) if vals else 0.0, ok


def match_columns(rows, sem, ctx=None, base=None):
    """{prop: {"col", "score", "transform"}}: the best column for each property, name and values agreeing."""
    rows = rows[:SAMPLE]
    cols = Counter(k for r in rows for k in r)
    labels = _labels(rows)
    props = sem.p.schema.props
    name_prop = sem.p.name_field
    scored = []
    for col, n in cols.items():
        vals = [r[col] for r in rows if col in r]
        fill = n / len(rows)
        distinct = len({str(v) for v in vals}) / len(vals)
        for prop, spec in props.items():
            ns = sem.name_score(prop, col, labels.get(col))
            if ns < 0.55:
                continue
            ts, ok = sem.type_score(prop, col, vals, ctx)
            if ts < (0.1 if spec.enum else 0.4):
                continue
            if prop == name_prop:
                typical = statistics.median(len(str(v)) for v in vals)
                if distinct < 0.3 or fill < 0.8 or typical > 160:
                    continue
            if prop == "url" and distinct < 0.6:
                continue
            through_list = 0.8 if "[]." in col and spec.kind != "list" and not (sem.p.rules.get(prop) or {}).get("plural") else 1.0
            s = ns * (0.5 + 0.5 * ts) * (0.45 + 0.55 * fill) * through_list
            if s >= 0.42:
                scored.append((s, prop, col))
    out, used = {}, {}
    for s, prop, col in sorted(scored, key=lambda x: (-x[0], len(x[2]))):
        if prop in out or col in used:      # one column states one fact; ranges are split below
            continue
        out[prop] = {"col": col, "score": round(s, 3), "transform": None}
        used[col] = prop
    _by_meaning(rows, cols, labels, sem, ctx, out)
    _shape_only(rows, cols, labels, sem, ctx, out)
    _own_link(rows, cols, sem, out)
    _ranges(rows, sem, ctx, out)
    _min_max(rows, cols, sem, out)
    return {p: m for p, m in out.items() if m["col"] not in (sem.p.rules.get(p) or {}).get("not_columns", ())}


def _by_meaning(rows, cols, labels, sem, ctx, out):
    """Columns whose names share no word with a property, but mean what its description says."""
    if not set(sem.means) - set(out):
        return
    used, called = {m["col"] for m in out.values()}, {}
    for c in cols:
        parts = [p for p in re.split(r"[./]", re.sub(r"\[\]|#\d+", "", c)) if p]
        last = [t for p in parts[-2:] for t in tokens(p.split(":")[-1]) if t not in FILLER]
        if c not in used and cols[c] >= 0.2 * len(rows):
            called[c] = labels.get(c) or " ".join(last)
    is_what = sem.guess([w.lower().strip(" :") for w in called.values()])
    for c, w in sorted(called.items(), key=lambda x: (-cols[x[0]], len(x[0]))):
        prop = is_what.get(w.lower().strip(" :"))
        if prop and prop not in out and not sem.barred(prop, c):
            ts, _ = sem.type_score(prop, c, [r[c] for r in rows if c in r], ctx)
            if ts >= 0.6:
                out[prop] = {"col": c, "score": 0.6, "transform": None}


def _shape_only(rows, cols, labels, sem, ctx, out):
    """HTML columns often have meaningless names. The title and link of a card can still be told by shape."""
    if not any("/" in c or "@" in c for c in cols):
        return
    props = sem.p.schema.props
    n = len(rows)

    def distinct(c):
        vs = [str(r[c]) for r in rows if c in r]
        return len(set(vs)) / len(vs) if vs else 0
    if "url" in props and "url" not in out:
        links = [c for c in cols if c.split("#")[0].endswith("@href") and cols[c] >= 0.7 * n and distinct(c) >= 0.8]
        if links:
            out["url"] = {"col": min(links, key=lambda c: (c != "self@href", c.count("/"), len(c))), "score": 0.6, "transform": None}
    if sem.p.name_field not in out:
        texts = []
        for c in cols:
            vs = [str(r[c]) for r in rows if c in r]
            med = statistics.median(len(v) for v in vs)
            if "@" in c or cols[c] < 0.8 * n or distinct(c) < 0.8 or not 4 <= med <= 120:
                continue
            if sum(1 for v in vs if as_datetime(v) or re.fullmatch(r"[\d\W]+", v)) > 0.3 * len(vs):
                continue
            heading = bool(re.search(r"/h[1-6](:|/|$|#)", c)) * 2 + bool(re.search(r"title|name|heading", c, re.I))
            texts.append((-heading, list(rows[0]).index(c) if c in rows[0] else 99, c))
        if texts:
            out[sem.p.name_field] = {"col": min(texts)[2], "score": 0.6, "transform": None}
    for prop in props:           # the one column of amounts on a card belongs to the one property that takes an amount
        if (sem.p.rules.get(prop) or {}).get("parser") == "money" and prop not in out:
            paid = [c for c in cols if "@" not in c and cols[c] >= 0.2 * n and sum(1 for r in rows if c in r and len(str(r[c])) <= 80 and money(r[c])) >= 0.5 * cols[c]]
            if paid:
                out[prop] = {"col": max(paid, key=lambda c: cols[c]), "score": 0.5, "transform": None}
            break                # the first such property in the schema; a second one must be named on the page
    if "startDate" in props and "startDate" not in out and "endDate" not in out:
        dated = [c for c in cols if c not in labels and cols[c] >= 0.5 * n
                 and sum(1 for r in rows if c in r and as_datetime(r[c])) >= 0.6 * cols[c]]
        if len(dated) == 1:      # two unlabelled dates could be anything; one is when it happens
            out["startDate"] = {"col": dated[0], "score": 0.5, "transform": None}


def _own_link(rows, cols, sem, out):
    """A name that is itself a link leads to its record; another link on the card (the host's page) does not."""
    name = (out.get(sem.p.name_field) or {}).get("col") or ""
    href = f"{name.split('@')[0]}@href"
    if "url" not in out or "/" not in name or "#" in name or out["url"]["col"] == href or cols.get(href, 0) < 0.7 * len(rows):
        return
    if len({str(r[href]) for r in rows if href in r}) >= 0.8 * cols[href]:
        out["url"] = {"col": href, "score": 0.9, "transform": None}


def _ranges(rows, sem, ctx, out):
    """'Oct 27 - Dec 22, 2026' in one column gives both ends."""
    if "endDate" not in sem.p.schema.props:
        return
    for a, b in (("startDate", "endDate"), ("endDate", "startDate")):
        if a in out:
            col = out[a]["col"]
            vals = [r[col] for r in rows if col in r and isinstance(r[col], str)]
            two = [v for v in vals if not re.match(r"^\d{4}-\d\d-\d\d[T ]\d", v) and N.date_range(v)[1]]
            if vals and len(two) >= 0.4 * len(vals) and (b not in out or out[b]["col"] == col):
                out["startDate"] = {"col": col, "score": out[a]["score"], "transform": "range_start"}
                out["endDate"] = {"col": col, "score": out[a]["score"], "transform": "range_end"}
                return
            if b in out and out[b]["col"] == col:        # one plain date cannot be both start and end
                out.pop(b if out[a]["score"] >= out[b]["score"] else a)
                return


def _min_max(rows, cols, sem, out):
    """min_x and max_x are one fact: '2-4'."""
    for prop, m in list(out.items()):
        if sem.p.schema.props[prop].kind != "text":
            continue
        base = [t for t in tokens(m["col"].rsplit(".", 1)[-1]) if t not in ("min", "max", "minimum", "maximum")]
        parent = m["col"].rsplit(".", 1)[0] if "." in m["col"] else ""
        sib = [c for c in cols if (c.rsplit(".", 1)[0] if "." in c else "") == parent]
        num = [c for c in sib if any(isinstance(r.get(c), int) and not isinstance(r.get(c), bool) for r in rows)]

        def named(words):
            return next((c for c in num if set(tokens(c.rsplit(".", 1)[-1])) & words
                         and set(base) & set(tokens(c.rsplit(".", 1)[-1]))), None)
        lo, hi = named({"min", "minimum"}), named({"max", "maximum"})
        size = {"size", "limit", "member", "count"}
        hi = hi or next((c for c in num if c != lo and set(tokens(c.rsplit(".", 1)[-1])) - size == set(base) - size), None)
        if lo and hi and lo != hi:
            m.update(col=lo, transform=f"to:{hi}")


def read_row(row, mapping, sem, ctx):
    """Apply a learned mapping to one record: ({prop: value}, {prop: raw})."""
    fields, raws = {}, {}
    for prop, m in mapping.items():
        if sem.barred(prop, m.get("col") or ""):       # learned before the profile ruled this column out
            continue
        t = m.get("transform") or ""
        if m.get("else") and sem.value(prop, m["col"], row.get(m["col"]), ctx, t) is None:
            t = m["else"]
        if t.startswith("template:"):
            tpl = t[9:]
            keys = re.findall(r"\{([^{}]+)\}", tpl)
            if all(row.get(k) not in (None, "") for k in keys):
                for k in keys:
                    tpl = tpl.replace("{" + k + "}", str(row[k]).strip("/"))
                fields[prop], raws[prop] = tpl, tpl
            continue
        v = row.get(m["col"])
        if t.startswith("to:"):
            hi = row.get(t[3:])
            if v is None and hi is None:
                continue
            lo_, hi_ = (v if v is not None else hi), (hi if hi is not None else v)
            fields[prop], raws[prop] = (str(lo_) if lo_ == hi_ else f"{lo_}-{hi_}"), f"{v}-{hi}"
            continue
        val = sem.value(prop, m["col"], v, ctx, t)
        if val is not None:
            fields[prop] = val
            raws[prop] = str(v)[:300]
    for prop, spec in sem.p.schema.props.items():      # enum flags can be spread over several columns
        if spec.enum and prop not in fields and prop in mapping:
            for m in mapping[prop].get("also", []):
                val = enum_value(m, row.get(m), sem.p.rules.get(prop) or {}, spec) if row.get(m) is not None else None
                if val:
                    fields[prop], raws[prop] = val, f"{m}={row.get(m)}"
                    break
    return fields, raws


def enum_columns(rows, sem):
    """Every column that can speak for an enum property (virtual, hybrid, is_online ...), best name first."""
    out = {}
    for prop, spec in sem.p.schema.props.items():
        if not spec.enum:
            continue
        rule = sem.p.rules.get(prop) or {}
        hits = []
        for col in {k for r in rows[:SAMPLE] for k in r}:
            got = sum(1 for r in rows[:SAMPLE] if col in r and enum_value(col, r[col], rule, spec))
            ns = sem.name_score(prop, col)
            is_flag = any(isinstance(r.get(col), bool) for r in rows[:SAMPLE])
            if got and (ns >= 0.55 or is_flag):
                hits.append((-ns, -got, col))
        if hits:
            out[prop] = [c for *_, c in sorted(hits)][:6]
    return out


def unescape(s):
    return _html.unescape(s)


def path_of(url):
    return urlsplit(url).path
