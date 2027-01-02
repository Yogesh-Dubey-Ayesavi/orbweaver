"""Everything one record's page says about it, for the facts a list leaves out.

A learned plan names the columns that were there when a site was learned. A page often says more, in other ways, so
what is still missing is looked for in each of them, the surest first:
  1. the record's own object in the page's data, the plain values standing beside it, and the lists it holds;
  2. structured data and 'label: value' lines (learn.page_facts);
  3. its sentences, read as English.
Only gaps are filled, except that a fuller text replaces a stub. What a page says of other records is not read.

Which facts, and the words that speak of them, are the profile's: a field with a `say` block is read here.
  say: {as: count, words, not_words}            how many of a thing there are: a list of three is three
  say: {as: amount, words, whole, not_words}    money: the whole sum where it is named, else its ranked parts added up
  say: {as: doer, words}                        who does it: '<verb>ed by X'
  say: {as: prose}                              the page's own running text
"""
import re

from lxml import html as lhtml

from . import normalize as N
from . import records as R
from .extract import visible_text
from .meaning import nlp

STATUS, UNSET, UNSAID = "date_status", "not_announced", "not_stated"
STUB = 200                      # a text shorter than this is a teaser
SURE = 0.75
NUMBER = {"two": 2, "three": 3, "four": 4, "five": 5, "six": 6, "seven": 7, "eight": 8}
ROMAN = {"i": 1, "ii": 2, "iii": 3, "iv": 4, "v": 5, "vi": 6}
RANK = re.compile(r"\b(1st|2nd|3rd|first|second|third|winners?|runners?[- ]?up)\b", re.I)
AMOUNT = re.compile(r"(?:[$€£₹]|\b(?:USD|EUR|GBP|INR|Rs\.?|CAD|AUD|SGD)\s?)\s?\d[\d,.]*(?:\s?(?:k|m|lakhs?|lacs?|crores?|cr|L|million|thousand)\b)?", re.I)
OTHERS = re.compile(r"^(?:more|other|similar|related|recommended|explore more)\b(?!.*\b(?:info|detail|about|inform)).{3,45}$|^you (?:may|might) (?:also )?like", re.I)


def said_as(profile, kind=None):
    """{field: its `say` block}"""
    out = {}
    for k in profile.schema.props:
        say = (profile.rules.get(k) or {}).get("say")
        if say and kind in (None, say["as"]):
            out[k] = say
    return out


def trim(page):
    """The page without what follows a heading that turns to other records. Left whole if little would remain."""
    try:
        root = lhtml.fromstring(page)
    except Exception:  # noqa: BLE001 - what cannot be parsed cannot be trimmed
        return page
    for h in root.xpath("//h2 | //h3 | //h4 | //h5 | //h6"):
        if OTHERS.match(" ".join(h.text_content().split())):
            for el in h.xpath("following::*[not(self::script)]"):
                if el.getparent() is not None and not el.xpath(".//script"):
                    el.drop_tree()
            return lhtml.tostring(root, encoding="unicode") if len(visible_text(root)) >= STUB else page
    return page


def counted(profile, obj):
    """{field: number} for lists a record's data keeps under the words of a `count` field."""
    out = {}
    for field, say in said_as(profile, "count").items():
        for k, v in obj.items() if isinstance(obj, dict) else ():
            if isinstance(v, list) and v and all(isinstance(x, dict) for x in v) and R.tokens(k) and R.tokens(k)[-1] in say["words"]:
                n = sum(1 for x in v if not (x.get("is_hidden") or x.get("is_inactive")))
                if 0 < n <= R.MAX_COUNT:
                    out[field] = n
                    break
    return out


def gifts_only(obj):
    """What it lists as won is all things, none of it money."""
    lists = [v for v in obj.values() if isinstance(v, list)] if isinstance(obj, dict) else []
    kinds = [[str(v).lower() for k, v in x.items() if k.lower().endswith("type") and v] for part in lists for x in part if isinstance(x, dict)]
    said = [k for k in kinds if {"kind", "in kind", "in-kind", "in_kind", "cash"} & set(k)]
    return bool(said) and not any("cash" in k for k in said)


def summed(profile, obj):
    """{field: (amount, words)} where a record's data gives an `amount` field only as a sentence under its own name."""
    out = {}
    for field, say in said_as(profile, "amount").items():
        for k, v in obj.items() if isinstance(obj, dict) else ():
            name = R.tokens(k)
            if isinstance(v, str) and v.strip() and {t.rstrip("s") for t in name} & set(say["words"]):
                got, said = amount_said(say, [f"{' '.join(name)}: {x.strip()}" for x in v.split("\n") if x.strip()])
                if got and not (gifts_only(obj) and not CASH.search(said)):
                    out[field] = got, said
                    break
    return out


def text_lines(obj):
    """The lines of the running text a record's data gives, as on its page."""
    from . import signup
    texts = [v for v in obj.values() if isinstance(v, str) and len(v) >= STUB] if isinstance(obj, dict) else []
    root = signup.parse(f"<html><body>{max(texts, key=len)}</body></html>") if texts else None
    return [x.strip() for x in visible_text(root).split("\n") if x.strip()][:1500] if root is not None else []


def told(profile, obj, have):
    """({field: value}, {field: raw}) for counts and amounts a record's data gives only in its running text. The text
    is read with its layout kept: a heading or a list item is a line of its own, as on the page."""
    from . import signup
    texts = [v for v in obj.values() if isinstance(v, str) and len(v) >= STUB] if isinstance(obj, dict) else []
    left = [(k, say) for k, say in said_as(profile).items() if say["as"] in ("count", "amount") and have.get(k) in (None, "", [])]
    got, raws = {}, {}
    root = signup.parse(f"<html><body>{max(texts, key=len)}</body></html>") if texts and left else None
    if root is not None:
        lines = [x.strip() for x in visible_text(root).split("\n") if x.strip()][:1500]
        for k, say in left:
            v, said = READ[say["as"]](say, lines)
            if v and not (say["as"] == "amount" and gifts_only(obj) and not CASH.search(said)):
                got[k], raws[k] = v, said
    return got, raws


def _span(part, ctx):
    return tuple(next((R.as_datetime(part[k], ctx, end=i == 1) for k in ks if part.get(k)), None)
                 for i, ks in enumerate((("start_date", "startDate"), ("end_date", "endDate"))))


def stages(profile, obj, ctx):
    """[(first, last)] of the dated parts a record is held in, from the list it keeps under the words of a `count` field."""
    words, out = {w for say in said_as(profile, "count").values() for w in say["words"]}, []
    for k, v in obj.items():
        if isinstance(v, list) and R.tokens(k) and R.tokens(k)[-1] in words:
            for x in v:
                if isinstance(x, dict) and not (x.get("is_hidden") or x.get("is_inactive")):
                    inner = [y for d in x.values() if isinstance(d, list) for y in d if isinstance(y, dict)]
                    out += [ab for ab in [next((_span(y, ctx) for y in (x, *inner) if _span(y, ctx)[0]), (None, None))] if ab[0]]
    return out


NOT_IT = re.compile(r"regist|deadline|last date|submi|result|announce|appl(?:y|ication)|clos|round|posted|publish", re.I)
CASH = re.compile(r"\bcash\b|\bmoney\b", re.I)
A_PART = 21                    # days: a festival is held in days; a longer spell is how long its page is up


def day_said(s, obj, ctx, opens):
    """((first, last), line) where the record's running text gives its day: labelled 'Date', or standing alone in a
    line with no other day beside it that could be meant. A line about entries, results or rounds is about those."""
    from . import signup
    texts = [v for v in obj.values() if isinstance(v, str) and len(v) >= STUB]
    root = signup.parse(f"<html><body>{max(texts, key=len)}</body></html>") if texts else None
    if root is None:
        return None, None
    names = {"date", "dates", "date & time", "date and time", "date/time", "day", "when", *((s.p.rules.get("startDate") or {}).get("aliases") or [])}
    labelled = re.compile(rf"^\W*(?:{'|'.join(map(re.escape, sorted(names, key=len, reverse=True)))})\b\s*[:\-–—]?\s*", re.I)
    lines, alone = [x.strip() for x in visible_text(root).split("\n") if x.strip()][:1500], {}

    def read(x):
        x = re.sub(r"\b(\d{1,2})(?:st|nd|rd|th)\b", r"\1", x, flags=re.I)                      # '11th–13th' is '11–13'
        x = re.sub(r"\b(\d{1,2}) ?(?:&|and|to) ?(?=\d{1,2}\b)", r"\1-", x, flags=re.I)          # '5 & 6 February' is '5-6 February'
        if MONTH_WORD.search(x) and not re.search(r"\b\d{4}\b", x):                             # no year: the first such day after entries open
            m = re.search(rf"(?:\d{{1,2}} ?[-–—] ?)?\d{{1,2}} {MONTH_WORD.pattern}|{MONTH_WORD.pattern} \d{{1,2}}(?: ?[-–—] ?\d{{1,2}})?", x, re.I)
            year = int(str(opens)[:4])
            return next((g for y in (year, year + 1) for g in [read(f"{m[0]} {y}" if m[0][0].isdigit() else f"{m[0]}, {y}")] if g and str(g[0])[:10] >= str(opens)[:10]), None) if m else None
        a, b = N.date_range(x)
        a = a or R.as_datetime(x, ctx)
        return (a, b or a) if a else None
    for i, x in enumerate(lines):
        above = lines[i - 1] if i else ""
        if len(x) > 120 or not re.search(r"\d", x) or NOT_IT.search(x) or (len(above) < 60 and NOT_IT.search(above) and not re.search(r":\s*\S", above)):
            continue
        label = labelled.match(x)
        rest = re.split(r"[|(]|, (?=[a-z])", x[label.end():] if label else x)[0].strip(" .")
        got = read(rest)
        if got and (label or (labelled.fullmatch(above))):
            return got, x
        if got and len(re.sub(r"[\W\d]+", "", re.sub(MONTH_WORD, "", rest))) <= 14:
            alone.setdefault(got, x)
    if len(alone) == 1:
        return next(iter(alone.items()))
    # a sentence that puts the thing itself on a day: 'Online workshop on 2nd Jan, 2027', 'will be held on 5 March'
    from . import meaning
    found = {}
    some = [x[:300] for x in lines if meaning.DAY_SPOT.search(x) and not NOT_IT.search(x)][:20]
    for doc in nlp().pipe(some):
        for m in meaning.DAY_SPOT.finditer(doc.text):
            span = doc.char_span(m.start(), m.end(), alignment_mode="expand")
            up = span.root.head if span is not None else None
            hops = 0
            while up is not None and up.pos_ not in ("ADP", "VERB", "AUX") and up.head is not up and hops < 3:
                up, hops = up.head, hops + 1
            if up is None or up.lower_ not in ("on", "from"):
                continue
            what = up.head
            if what.lemma_.lower() in HELD or what.lemma_.lower().rstrip("s") in names or what.lemma_.lower() in OCCASION:
                got = read(doc.text[m.start():m.end() + 18])  or read(m[0])
                if got:
                    found.setdefault(got, doc.text)
    return next(iter(found.items())) if len(found) == 1 else (None, None)


HELD = {"hold", "conduct", "take", "schedule", "organize", "organise", "host", "happen", "occur", "begin", "start", "commence", "kick"}
OCCASION = {"event", "workshop", "webinar", "session", "conference", "seminar", "competition", "contest", "fest", "festival", "summit", "meetup", "bootcamp", "masterclass"}
PENDING = re.compile(r"\b(?:tba|tbd|tbc|announc\w*|reveal\w*|disclos\w*|declar\w*|finali[sz]\w*|confirm\w*|coming soon|open\w* soon|soon)\b", re.I)
YET = re.compile(r"^\W*(?:tba|tbd|tbc|to be (?:announced|decided|declared|confirmed|revealed|updated|finali[sz]ed|disclosed)(?: soon| later| shortly)?|(?:will be |yet to be |not (?:yet )?)(?:announced|decided|declared|confirmed|revealed|updated|finali[sz]ed|disclosed)(?: (?:yet|soon|shortly|later))*|(?:coming|announcing|opens?|opening) soon)\W*$", re.I)
TELL = {"announce", "reveal", "disclose", "declare", "decide", "confirm", "finalize", "finalise", "update", "release", "share", "publish"}


def to_come(profile, lines):
    """{field: the words} for facts the text itself says are still to be told: 'Dates: TBA', 'the fee will be
    revealed soon', 'registrations open soon'. What was already told ('has been announced') or is told of something
    else ('results will be announced') does not count: only the thing announced is looked at, as the parse gives it."""
    rules = {f: r["later"] for f, r in profile.rules.items() if r.get("later")}
    if not rules:
        return {}
    out = {}
    root_of = lambda w: w.lower().rstrip("s")      # noqa: E731

    def about(words, line, opening=False):
        have = {root_of(w) for w in words}
        for f, r in rules.items():
            if f not in out and (not opening or r.get("opens")) and have & {root_of(w) for w in r["words"]} and not have & {root_of(w) for w in r.get("not_words", ())}:
                out[f] = line[:200]
    said = []
    for i, x in enumerate(lines):
        if not PENDING.search(x):
            continue
        head, sep, rest = x.partition(":") if ":" in x[:60] else re.split(r"(\s[-–—|]\s)", x, maxsplit=1) if re.search(r"\s[-–—|]\s", x[:60]) else (x, "", "")
        if sep and len(head) <= 50 and YET.match(rest):
            about(re.findall(r"[A-Za-z]+", head), x)
        elif YET.match(x) and i and len(lines[i - 1]) <= 50:
            about(re.findall(r"[A-Za-z]+", lines[i - 1]), f"{lines[i - 1]} {x}")
        else:
            said.append(x[:300])
    for doc in nlp().pipe(said[:40]):
        for v in doc:
            opening = v.lemma_.lower() == "open" and any(t.lower_ in ("soon", "shortly") for t in v.subtree)
            if not (opening or v.lemma_.lower() in TELL and v.tag_ == "VBN"):
                continue
            aux = {t.lower_ for t in v.children if t.dep_ in ("aux", "auxpass")}
            ahead = aux & {"will", "shall"} or {"to", "be"} <= aux or any(t.lower_ in ("yet", "soon", "shortly") for t in v.children)
            if not (opening or ahead) or aux & {"has", "have", "had", "was", "were"} and not any(t.lower_ in ("not", "yet") for t in v.children):
                continue
            subj = next((t for t in v.children if t.dep_ in ("nsubj", "nsubjpass")), None)
            if subj is None and v.head.lemma_ in ("be", "have"):          # 'the dates are yet to be announced'
                subj = next((t for t in v.head.children if t.dep_ in ("nsubj", "nsubjpass")), None)
            if subj is not None:
                about([t.text for t in subj.subtree], doc.text, opening)
    return out


def statuses(profile, lines, have):
    """({status: not_announced}, {status: the words}) for the facts `have` lacks and the text promises."""
    got, raws = {}, {}
    for f, line in to_come(profile, lines).items():
        status = profile.rules[f]["later"]["status"]
        if have.get(f) in (None, "", []) and status in profile.schema.props:
            got[status], raws[status] = UNSET, line
    return got, raws


MONTH_WORD = re.compile(r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|oct|nov|dec)[a-z]*", re.I)


def held(s, obj, got, ctx):
    """({startDate, endDate}, raws) where the record's own dates are only those between which one can register. The day
    is looked for in the parts it is held in, in what it belongs to (a festival), then in its text. {} when its own
    dates are its own. Where nothing gives the day, it is not announced yet: STATUS says so, and the wrong day is None."""
    flat = R.flatten(obj)
    must = (s.p.rules.get("registration_deadline") or {}).get("must_say") or []
    window = {R.as_datetime(v, ctx) for c, v in flat.items() if isinstance(v, str) and any(w in c.rsplit(".", 1)[-1].lower() for w in must) and re.match(r"\d{4}-\d\d-\d\d", v)} - {None}
    first, last = _span(obj, ctx)
    if not ({first, last} - {None}) & window:
        return {}, {}
    at = lambda v: N.to_aware(str(v))      # noqa: E731
    shut = got.get("registration_deadline")
    opens = min(window, key=at)

    def fits(a, b):
        return at(b) >= at(a) and str(a)[:10] > str(opens)[:10]
    def entering(a, b):
        """A part as long as entries are open is the time to enter or hand in, not the event."""
        return shut and b and (at(a) - at(opens)).days <= 2 and abs((at(b) - at(shut)).total_seconds()) <= 2 * 86400
    every = stages(s.p, obj, ctx)
    parts = [p for p in every if not entering(*p)]

    def from_parts():
        a, b = min((p[0] for p in parts), key=at), max((p[1] or p[0] for p in parts), key=at)
        if at(b) >= at(a) >= at(opens):
            return {"startDate": a, "endDate": b}, {"startDate": f"the first of its {len(parts)} dated parts: {a}", "endDate": f"the last of its {len(parts)} dated parts: {b}"}
        return None
    early = shut and all(at(p[1] or p[0]) <= at(shut) for p in parts)            # all of it over before entries close
    if parts and not early and from_parts():
        return from_parts()
    for name, part in obj.items():
        if isinstance(part, dict):
            a, b = _span(part, ctx)
            if a and b and fits(a, b) and (at(b) - at(a)).days <= A_PART and not (shut and b[:10] < str(shut)[:10]):
                return {"startDate": a, "endDate": b}, {"startDate": f"{name}: {a}", "endDate": f"{name}: {b}"}
    said, line = day_said(s, obj, ctx, opens)
    if said and fits(*said) and (at(said[0]) - at(shut or opens)).days <= 200:
        return {"startDate": said[0], "endDate": said[1]}, {"startDate": line, "endDate": line}
    parts = parts or every
    if parts and from_parts():                       # nothing better: a contest one enters by taking part
        return from_parts()
    if STATUS in s.p.schema.props and first in window:
        return {STATUS: UNSAID, "startDate": None, **({"endDate": None} if last in window else {})}, {STATUS: "its first day is the day registration opens, and nothing else gives one"}
    return {}, {}


def posted(obj, day, ctx):
    """Is this 'first day' from the list only the day the record, or what it belongs to, went up?"""
    for part in (obj, *(v for v in obj.values() if isinstance(v, dict))):
        a, b = _span(part, ctx)
        if day and a and a[:16] == str(day)[:16] and (part is obj or not b or (N.to_aware(b) - N.to_aware(a)).days > A_PART):
            return True
    return False


def place(obj, col, city):
    """The whole address where the learned column is only its city."""
    parts, last = col.split("."), col.rsplit(".", 1)[-1]
    o = obj
    for p in parts[:-1]:
        o = o.get(p) if isinstance(o, dict) else None
    if last != "city" or not isinstance(o, dict):
        return city
    said = [N.clean(o[k]) for k in ("address", "city", "state") if isinstance(o.get(k), str) and o[k].strip()]
    return ", ".join(x for i, x in enumerate(said) if not any(x.lower() in y.lower() for y in said[:i])) or city


def _beside(blob, path):
    """The plain values standing next to a record's object, level by level upwards: a page keeps its totals there."""
    parts, out = [x for x in path.split(".") if x], {}
    for n in range(len(parts) - 1, max(-1, len(parts) - 3), -1):
        o = blob
        for part in parts[:n]:
            o = o.get(part) if isinstance(o, dict) else o[int(part)]
        if isinstance(o, dict):
            for k, v in R.flatten({k: v for k, v in o.items() if not isinstance(v, (dict, list))}).items():
                out.setdefault(k, v)
    return out


def from_data(s, page, name, url):
    from .learn import find_object
    got, raws = {}, {}
    for blob in R.embedded_json(page):
        path = find_object(blob, name)
        if path is None:
            continue
        o = blob
        for part in [x for x in path.split(".") if x]:
            o = o.get(part) if isinstance(o, dict) else o[int(part)]
        for k, n in counted(s.p, o).items():
            if k not in got:
                got[k], raws[k] = n, f"{n} listed"
        for row, sure in ((R.flatten(o), SURE), (_beside(blob, path), 0.8)):
            cols = {k: m for k, m in R.match_columns([row], s.sem, s.ctx(url)).items() if k in said_as(s.p) and m["score"] >= sure} if row else {}
            more, said = R.read_row(row, cols, s.sem, s.ctx(url))
            for k, v in more.items():
                if v not in (None, "", []) and k not in got:
                    got[k], raws[k] = v, said.get(k)
    return got, raws


def count_said(say, lines):
    words, seen = "|".join(map(re.escape, say["words"])), set()
    for x in lines:
        m = re.match(rf"^\W*(?:{words})\s*[-#:]?\s*(\d{{1,2}}|i{{1,3}}|iv|vi?)\b", x, re.I)
        if m:
            seen.add(int(m[1]) if m[1].isdigit() else ROMAN.get(m[1].lower(), 0))
    n = 0
    while n + 1 in seen:
        n += 1
    if 2 <= n <= R.MAX_COUNT:
        return n, f"numbered 1 to {n} on its page"
    near = [x[:400] for x in lines if re.search(rf"\b(?:{words})s\b|-(?:{words})\b", x, re.I)][:20]
    for doc in nlp().pipe(near):
        for t in doc:
            joined = t.i and doc[t.i - 1].text == "-"                      # 'a two-round event'
            if t.lower_.rstrip("s") not in say["words"] or not (t.lower_.endswith("s") or joined):
                continue
            before = [*doc[max(0, t.i - 3):t.i], *(c for c in t.children if c.dep_ == "nummod" and c.i < t.i - 3)]
            if any(w.lower_ in say.get("not_words", ()) for w in before):
                continue
            for w in before:
                v = int(w.text) if w.text.isdigit() else NUMBER.get(w.lower_)
                if v and 2 <= v <= R.MAX_COUNT:
                    return v, doc.text[:200]
    for doc in nlp().pipe([x[:400] for x in lines if re.search(rf"\b(?:one|single)\b.*\b(?:{words})\b", x, re.I)][:10]):
        for t in doc:
            if t.lower_ in say["words"] and any(c.lower_ in ("one", "single") for c in t.children):
                return 1, doc.text[:200]
    more = re.compile(rf"\b(?:final|last|next|second|preliminary|qualifying)\W+(?:{words})\b|\b(?:{words})s\b", re.I)
    return (1, "only the first is numbered on its page") if seen == {1} and not any(map(more.search, lines)) else (None, None)


def amount_said(say, lines):
    """The whole sum where the page names it, else its ranked parts added up."""
    about, all_of, never = set(say["words"]), set(say.get("whole", ())), set(say.get("not_words", ()))
    whole, ranked = [], {}
    lines = [s for x in lines for s in (re.split(r"(?<=[.!?])\s+(?=[A-Z])", x) if len(x) > 220 else [x])]
    for i, x in enumerate(lines):
        if len(x) > 220 or not AMOUNT.search(x):          # a long paragraph with a sum in it speaks of many things
            continue
        said = f"{lines[i - 1]} {x}" if i and len(lines[i - 1]) < 60 and not AMOUNT.search(lines[i - 1]) else x      # a label above its amount
        words = {w for t in re.findall(r"[A-Za-z]+", re.sub(r"\b(?:non?|not)[- ](?=[a-z])", "non", said.lower())) for w in (t, t[:-1] if t.endswith("s") else t)}
        rank = RANK.search(said)
        amounts = [a for a in (R.money(m[0]) for m in AMOUNT.finditer(x)) if a]
        if words & never or not amounts:
            continue
        if words & all_of and words & about:
            whole.append((amounts, said))
        elif rank and len(amounts) == 1:
            ranked.setdefault(rank[0].lower(), (amounts[0], said))
    if any(re.search(r"\bin[- ]kind\b", x, re.I) for x in lines) and not any(re.search(r"\bcash\b", x, re.I) for x in lines):
        return None, None                                           # gifts said to be worth so much, not money
    if whole:
        cur = whole[0][0][0].split()[0]
        best = max(((float(a.split()[1]), a, said) for am, said in whole for a in am if a.startswith(cur)), key=lambda z: z[0])
        return best[1], best[2][:200]
    if ranked:
        got = R.money([a for a, _ in ranked.values()])
        return (got, "; ".join(t for _, t in ranked.values())[:200]) if got else (None, None)
    return None, None


def doer_said(say, lines):
    verbs = set(say["words"])
    for doc in nlp().pipe([x[:400] for x in lines if re.search(r"\bby\b", x, re.I) and re.search("|".join(map(re.escape, verbs)), x, re.I)][:12]):
        for t in doc:
            if t.lower_ != "by" or not any(w.lower_ in verbs for w in doc[max(0, t.i - 3):t.i]):
                continue
            name = []
            for w in doc[t.i + 1:t.i + 14]:
                if not name and w.lower_ in ("the", ":"):
                    continue
                if w.text[:1].isupper() or w.text[:1].isdigit() or (name and w.lower_ in ("of", "and", "&", "for", "the", "de", "-", "'s", "’s", ".")):
                    name.append(w)
                else:
                    break
            while name and not (name[-1].text[:1].isupper() or name[-1].text[:1].isdigit()):
                name.pop()
            said = doc[name[0].i:name[-1].i + 1].text if name else ""
            if 2 < len(said) <= 90 and re.search(r"[A-Za-z]{2}", said):
                return said, doc.text[:200]
    return None, None


def prose_said(say, lines):
    """The page's own prose: the first run of real sentences."""
    out = []
    for x in lines:
        if len(x) >= 80 and re.search(r"[a-z]{3,} [a-z]{2,} [a-z]{2,}", x) and not re.search(r"cookie|privacy policy|sign in|log in|all rights reserved", x, re.I):
            out.append(x)
            if sum(map(len, out)) > 1200:
                break
        elif out and sum(map(len, out)) >= STUB and len(x) < 40:
            break
    text = N.clean(" ".join(dict.fromkeys(out)))
    return (text[:4000], "its own page") if len(text) >= STUB else (None, None)


READ = {"count": count_said, "amount": amount_said, "doer": doer_said, "prose": prose_said}


def about_it(root, name, common=()):
    """Does this page speak of the record of this name (and not of another, or of everything)?"""
    words = {w for w in re.findall(r"\w{3,}", N.label(name).lower()) if w not in ("the", "and", "for") and not any(rx.search(w) for rx in common)}
    heads = " ".join(root.xpath("//title//text() | //h1//text() | //meta[@property='og:title']/@content")).lower()
    return bool(words) and sum(w in heads for w in words) >= 0.6 * len(words)


def missing(profile, got):
    return [k for k, say in said_as(profile).items() if got.get(k) in (None, "", []) or (say["as"] == "prose" and len(str(got[k])) < STUB)]


def fill(s, body, url, name, have):
    """({prop: value}, {prop: raw}) for what `have` lacks, from this page."""
    from . import signup
    from .learn import page_facts
    say = said_as(s.p)
    if not missing(s.p, have):
        return {}, {}
    got, raws = {}, {}

    def take(more, said):
        for k in missing(s.p, {**have, **got}):
            v = N.label(more[k]) if say[k]["as"] == "doer" and more.get(k) else more.get(k)
            if say[k]["as"] == "doer" and v and re.match(r"(?:send|contact|write|ask|email|call|view|follow|message)\b", str(v), re.I):
                continue                                                    # 'Contact the organisers: Send queries', not a name
            if v not in (None, "", []) and not (say[k]["as"] == "prose" and len(str(v)) <= len(str(got.get(k) or have.get(k) or ""))):
                got[k], raws[k] = v, said.get(k)
    page = body.decode("utf-8", "replace") if isinstance(body, bytes) else body
    take(*from_data(s, page, N.label(name), url))
    if missing(s.p, {**have, **got}):
        page = trim(page)
        take(*page_facts(s, page.encode(), url))
    left = missing(s.p, {**have, **got})
    root = signup.parse(page) if left else None
    if root is not None:
        lines = [x.strip() for x in visible_text(root).split("\n") if x.strip()][:1500]
        for k in left:
            v, said = READ[say[k]["as"]](say[k], lines)
            if v:
                take({k: v}, {k: said})
    return got, raws
