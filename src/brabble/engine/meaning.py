"""What a page says happens on each day it names, read the way a person reads it.

No fixed phrasings. Each sentence that names a day is parsed (spaCy's small English model, on the CPU). The day is
tied to the clause it belongs to: in 'register before the event starts on 19 December' the day belongs to 'the event
starts', not to 'register'. The words of that clause are reduced to their base form and to what they mean:

  entry    taking part: register, apply, sign up, enrol, join, RSVP, tickets, entries ...
  hand_in  handing in work: submit, submission, upload, deliver ...
  close    an end: close, deadline, due, last, until, before, ends, expires ...
  open     a beginning: opens, starts, begins, launches, from ...

so 'Applications close on 21 Dec', 'Last day to apply is 21 Dec', 'You can sign up until 21 Dec' and 'Registration
deadline: 21 Dec' all say the same thing, and 'Submit your project before 21 Dec' says another. A short label line
('Registration deadline') is read with the day under it; a table row is read with its column headings. Where the parse
gives the day no words that mean anything, the words nearest to it are used instead.
"""
import re
import threading

from lxml import etree

ENTRY = {"register", "registration", "registrations", "apply", "application", "applications", "applicant", "signup",
         "enrol", "enroll", "enrolment", "enrollment", "join", "participate", "participation", "rsvp", "ticket", "tickets",
         "entry", "entries", "admission", "admissions", "booking", "reserve", "reservation", "nomination", "nominate"}
HAND_IN = {"submit", "submission", "submissions", "upload", "deliver", "deliverable", "hand", "handin", "project", "prototype"}
CLOSE = {"close", "closing", "closed", "end", "ending", "deadline", "due", "last", "final", "until", "till", "before",
         "by", "expire", "expiry", "cutoff", "stop", "latest", "shut", "wind"}
OPEN = {"open", "opening", "start", "begin", "beginning", "launch", "commence", "kickoff", "from"}
MONTH = r"(?:jan|feb|mar|apr|may|jun|jul|aug|sep|sept|oct|nov|dec)[a-z]*\.?"
YEAR = r"(?: \d{4}| '?(?:2[5-9]|3\d)(?=\s*(?:[,.)]|$)))"        # '2027', or '27 where nothing else could be meant
DAY_SPOT = re.compile(rf"\b(?:\d{{4}}-\d\d-\d\d(?:[T ][\d:.+-]+Z?)?|\d{{1,2}}(?:st|nd|rd|th)?(?: of)? {MONTH},?{YEAR}?"
                      rf"|{MONTH} \d{{1,2}}(?:st|nd|rd|th)?,?{YEAR}?)(?:,? (?:at )?\d{{1,2}}(?::\d\d)? ?(?:am|pm)?(?: [A-Z]{{2,4}})?)?", re.I)
SHORT_YEAR = re.compile(rf"(\d{{1,2}}(?:st|nd|rd|th)?(?: of)? {MONTH},?|{MONTH} \d{{1,2}}(?:st|nd|rd|th)?,) '?(2[5-9]|3\d)(?=\s*(?:[,.)]|$))", re.I)
_nlp, _lock = None, threading.Lock()


def spelled(text, m):
    """The day found at `m`, its year in full: '20 Jan 27' is in 2027, but '5 Jan 30 teams' names no year."""
    y = SHORT_YEAR.match(text, m.start())
    return f"{y[1]} 20{y[2]}{text[y.end():max(y.end(), m.end())]}" if y else m[0]


def nlp():
    global _nlp
    with _lock:
        if _nlp is None:
            import spacy
            try:
                _nlp = spacy.load("en_core_web_sm", disable=["ner"])
            except OSError:          # no model: base forms only, and the nearest words stand in for the parse
                _nlp = spacy.blank("en")
        return _nlp


def lines_of(root):
    """The page as lines a person reads: table rows with their headings, a label joined to the value under it."""
    root = etree.fromstring(etree.tostring(root), etree.HTMLParser()) if root is not None else None
    if root is None:
        return []
    for bad in root.xpath("//script | //style | //noscript | //svg | //template"):
        bad.getparent().remove(bad)
    for cell in root.xpath("//*[@data-iso-date]"):          # a day written for machines is the surest form of it
        if cell.get("data-iso-date"):
            for k in list(cell):
                cell.remove(k)
            cell.text = cell.get("data-iso-date")
    for table in root.xpath("//table"):
        rows = table.xpath(".//tr")
        heads = [" ".join(c.xpath("string()").split()) for c in rows[0].xpath("./th")] if rows else []
        said = []
        for row in rows:
            cells = [" ".join(c.xpath("string()").split()) for c in row.xpath("./td | ./th")]
            if not cells or cells == heads:
                continue
            said += [f"{cells[0]} {heads[i] if i < len(heads) else ''}: {v}." for i, v in enumerate(cells[1:], 1) if v]
        p = etree.SubElement(table.getparent(), "p")
        p.text = "\n".join(said)
        table.getparent().replace(table, p)
    for el in root.xpath("//br | //p | //div | //li | //tr | //h1 | //h2 | //h3 | //h4 | //h5 | //h6 | //dt | //dd | //section | //label | //td | //th | //span"):
        el.tail = "\n" + (el.tail or "")
    raw = [" ".join(x.split()) for x in "".join(root.itertext()).split("\n")]
    raw = [x for x in raw if x]
    out = []
    for i, x in enumerate(raw):
        label = out and len(out[-1].split()) <= 6 and not re.search(r"[.!?:]$", out[-1]) and not DAY_SPOT.search(out[-1])
        if label and DAY_SPOT.match(x):
            out[-1] = f"{out[-1]}: {x}"
        else:
            out.append(x)
    return out


def _forms(w):
    """A word's base form and the word as written, with a plain ending taken off ('Ends', 'closes')."""
    forms = set(w.lower().replace("-", "").split())
    return forms | {f[:-1] for f in forms if f.endswith("s") and len(f) > 3}


def _concepts(words, weights=None):
    """How strongly the words speak of each idea: by the nearest word that speaks of it."""
    got = {"entry": 0.0, "hand_in": 0.0, "close": 0.0, "open": 0.0}
    for i, w in enumerate(words):
        forms = _forms(w)
        for name, bag in (("entry", ENTRY), ("hand_in", HAND_IN), ("close", CLOSE), ("open", OPEN)):
            if forms & bag:                                       # the nearest word for an idea speaks for it
                got[name] = max(got[name], weights[i] if weights else 1.0)
    return got


def _clause(span):
    """The words of the clause a day belongs to, without the day itself and without clauses hung on it."""
    head = span.root
    while head.head.i != head.i and head.pos_ not in ("VERB", "AUX") and head.dep_ not in ("ROOT",):
        head = head.head
    own = {t.i for t in span}
    out = []
    if head.dep_ == "conj" and not any(c.dep_.startswith("nsubj") for c in head.children):
        out += [x for c in head.head.children if c.dep_.startswith("nsubj") for x in c.subtree]   # 'entries open ... and close on': one subject
    for t in head.subtree:
        up, inside = t, True
        while up.i != head.i:                                     # leave out clauses of their own and their markers
            if up.dep_ in ("advcl", "ccomp", "mark", "parataxis") and up.i not in own:
                inside = False
                break
            up = up.head
        if inside and t.i not in own:
            out.append(t)
    return out


def _apart(a, b):
    """Steps between two words in the sentence's tree."""
    up = {t.i: n for n, t in enumerate([a, *a.ancestors])}
    for n, t in enumerate([b, *b.ancestors]):
        if t.i in up:
            return up[t.i] + n
    return 12


def _word(t):
    if t.lower_ == "sign" and any(c.lower_ == "up" for c in t.children):
        return "signup"
    if t.lower_ == "hand" and any(c.lower_ == "in" for c in t.children):
        return "handin"
    return f"{t.lemma_} {t.lower_}"


def days(root, read):
    """[(day, what happens, the sentence)] for every day the page names, in page order. What happens is one of
    'entries_close', 'hand_in_closes', 'entries_open', 'starts', or None when the page does not say."""
    lines = [x for x in lines_of(root) if DAY_SPOT.search(x)]
    out, model = [], nlp()
    for doc in model.pipe(lines[:200], batch_size=32):
        for m in DAY_SPOT.finditer(doc.text):
            day = read(spelled(doc.text, m))
            if not day:
                continue
            span = doc.char_span(m.start(), m.end(), alignment_mode="expand")
            if span is None:
                continue
            near = _clause(span) if model.has_pipe("parser") else []
            c = _concepts([_word(t) for t in near], [1 / _apart(t, span.root) for t in near])
            if not any(c.values()):                                   # the parse tied it to nothing: the nearest words
                lo = max(0, span.start - 8)
                c = _concepts([_word(t) for t in doc[lo:span.start]])
            if c["hand_in"] and (c["close"] or not c["open"]) and c["hand_in"] >= c["entry"]:
                what = "hand_in_closes"
            elif c["entry"] and c["close"] and c["close"] >= c["open"]:
                what = "entries_close"
            elif c["entry"] and c["open"]:
                what = "entries_open"
            elif c["open"]:
                what = "starts"
            else:
                what = None
            out.append((day, what, doc.text[:200]))
    return out
