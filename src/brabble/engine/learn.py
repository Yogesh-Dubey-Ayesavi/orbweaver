"""Learn how a site serves its listings, then harvest it without a browser.

`Learner.learn(url)` takes a bare address and works in steps, cheapest first:
  1. fetch the page as it is and look for records in its markup and embedded state;
  2. open it once in a browser and look for records in every data call it makes;
  3. rank what was found by how many upcoming, on-topic records it gives and how complete they are;
  4. prove the winner by replaying it directly, then work out how to get the next page;
  5. open one record and work out where its full details come from;
  6. if the page holds no records, follow its most promising links and try again.
The result is a plan: plain data, stored per site. `harvest` runs a plan and stops trusting it when the
site's output no longer looks like what was learned, which sends the site back to `learn`.
"""
import json
import math
import re
import time
from collections import Counter, defaultdict
from datetime import datetime, timezone
from urllib.parse import parse_qsl, unquote, urlencode, urlsplit, urlunsplit

from lxml import etree, html as lhtml

from . import normalize as N
from . import records as R
from . import facts, match, signup, urls
from .extract import Candidate, Extractor, heading, visible_text
from .fetch import Doc
from .render import KEYED

PAGE_KEY = re.compile(r"^(page|p|pg|pageno|page_?num(ber)?|page_?index|current_?page)$", re.I)
OFFSET_KEY = re.compile(r"^(offset|from|skip|start|start_?index)$", re.I)
SIZE_KEY = re.compile(r"^(size|limit|per_?page|page_?size|records|count|take|first|rows)$", re.I)
LISTY = re.compile(r"(s|all|open|upcoming|explore|listing|browse|online)/?$", re.I)
OVER = re.compile(r"^(past|ended|closed|completed|finished|over|expired|judging|judged|winners? announced|registrations? closed)$", re.I)
ARCHIVE = re.compile(r"past|archive|previous|completed|finished|ended|closed|expired", re.I)
COST = {"api": 1.0, "embedded": 0.97, "html": 0.8, "watched": 0.7, "rendered": 0.6}
LANG = re.compile(r"^/(?:[a-z]{2}|[a-z]{2}-[a-zA-Z]{2})(?:/|$)")
PLAN_VERSION = 1
VOUCH = 0.6                  # share of a page's records that must show the subject for its heading to count
UNPROVEN = "~unproven"       # marks a record only its list's heading spoke for


def site(url):
    """The registrable name, near enough: last two labels, or three for co.uk, com.au, gov.in and the like."""
    h = urls.host(url).split(".")
    n = 3 if len(h) > 2 and len(h[-1]) == 2 and h[-2] in ("co", "com", "gov", "ac", "org", "net", "edu") else 2
    return ".".join(h[-n:])


# ---- requests as data ------------------------------------------------------------------------------
def get_param(req, where, key):
    if where == "query":
        return dict(parse_qsl(urlsplit(req["url"]).query, keep_blank_values=True)).get(key)
    try:
        o = json.loads(req.get("body") or "")
    except ValueError:
        return None
    for part in key.split("."):
        o = o.get(part) if isinstance(o, dict) else None
    return o


def set_param(req, where, key, value):
    if where == "query":
        p = urlsplit(req["url"])
        q = [(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if k != key] + [(key, str(value))]
        return {**req, "url": urlunsplit((p.scheme, p.netloc, p.path, urlencode(q), ""))}
    o = json.loads(req.get("body") or "{}")
    cur = o
    parts = key.split(".")
    for part in parts[:-1]:
        cur = cur.setdefault(part, {})
    cur[parts[-1]] = value
    return {**req, "body": json.dumps(o)}


def params(req):
    """{(where, key): value} for everything a request can be varied by."""
    out = {("query", k): v for k, v in parse_qsl(urlsplit(req["url"]).query, keep_blank_values=True)}

    def walk(o, pre):
        for k, v in o.items():
            p = f"{pre}.{k}" if pre else k
            if isinstance(v, dict):
                walk(v, p)
            elif not isinstance(v, list):
                out[("body", p)] = v
    try:
        o = json.loads(req.get("body") or "")
        if isinstance(o, dict):
            walk(o, "")
    except ValueError:
        pass
    return out


def scalars(obj, path="", depth=0):
    if depth > 5:
        return
    if isinstance(obj, dict):
        for k, v in obj.items():
            yield from scalars(v, f"{path}.{k}" if path else str(k), depth + 1)
    elif not isinstance(obj, list) and obj not in (None, ""):
        yield path, obj


def lookup(obj, path):
    for part in path.split("."):
        obj = obj.get(part) if isinstance(obj, dict) else None
    return obj


SURE = "_sure"                   # in what a detail gives: the fields where it overrules the list, by a value or by none


class Site:
    """What both learning and harvesting need: the profile's eyes and one polite fetcher."""
    def __init__(self, profile, fetcher, now=None):
        self.p, self.f = profile, fetcher
        self.sem = R.Semantics(profile)
        self.ex = Extractor(profile)
        self.now = now or datetime.now(timezone.utc)
        self.name = profile.name_field
        d = profile.discovery
        self.hints, self.doubts = self.ex._terms(d["hints"], [])[0], self.ex._terms(d["doubts"], [])[0]
        self.rich = [k for k in profile.schema.props if k not in (self.name, "url", "edition", "eventAttendanceMode") and not profile.schema.props[k].stated]

    def ctx(self, base):
        return N.Ctx(base, self.ex.tz, self.ex.abbr)

    # ---- is this record something we want? ----------------------------------------------------------
    def live(self, fields):
        """Still open or still to come, by the latest date the record states. No date at all: not proven, unless the
        profile keeps what is undated; then only its closing date counts, and only once that has passed."""
        if self.p.undated:
            end = N.to_aware(str(fields.get(self.p.expiration.get("field")) or ""), end_of_day=True)
            return end is None or end >= self.now
        dates = [N.to_aware(fields[k], end_of_day=True) for k in fields
                 if self.p.schema.props[k].kind in ("date", "datetime") and isinstance(fields[k], str)]
        dates = [d for d in dates if d]
        return bool(dates) and max(dates) >= self.now

    def on_topic(self, fields, row, topical):
        """Weigh what the record says about itself against where it was found. One clear sign is enough; a
        doubtful name (say, a course on an events list) needs the subject in the name itself to outweigh it."""
        name = N.label(fields.get(self.name))
        if any(rx.search(name) for rx in self.ex.exclude):
            return False
        if not self.ex.include:
            return True
        short = " ".join(str(v) for v in row.values() if isinstance(v, str) and len(v) <= 30 and v != name)
        about = self.about(fields)
        score = 1.0 * bool(topical)
        score += 3.0 * _any(self.ex.include, name) + 1.5 * _any(self.ex.include, short) + 0.75 * _any(self.ex.include, about)
        score += 0.75 * _any(self.hints, name) - 2.0 * _any(self.doubts, name)
        path = re.sub(r"[-_/.]", " ", unquote(urlsplit(fields.get("url") or "").path))
        if _any(self.doubts, path) and not _any(self.ex.include + self.hints, f"{name} {path}"):
            score -= 2.0                      # the site files it under something else: /quiz/, /webinars/
        if about and len(about) > 80 and not _any(self.ex.include + self.hints, f"{name} {about} {short}"):
            score -= 0.5                      # it describes itself at length and never mentions the subject
        return score >= 1.0

    @staticmethod
    def about(fields):
        """Its description, without site addresses: 'hosted by <a site's name>' says nothing about the thing itself."""
        return re.sub(r"\b(?:[\w-]+\.)+[a-z]{2,}\b(?:/\S*)?", " ", N.label(fields.get("description"))[:1500], flags=re.I)

    def signs(self, fields, row):
        """The record itself names the subject: in its name, description, labels or its own address. With no set subject, all do."""
        if not self.ex.include:
            return True
        texts = [N.label(fields.get(self.name)), N.label(fields.get("description"))[:1500],
                 re.sub(r"[-_/.]", " ", unquote(urlsplit(fields.get("url") or "").path))]
        return _any(self.ex.include + self.hints, " ".join(texts + [str(v) for v in row.values() if isinstance(v, str) and len(v) <= 30]))

    def vouched(self, rows, plan_like, base):
        """Does this page of the list keep the promise of its heading? Most records must show the subject themselves.
        A site's search pads its results with anything once the real matches run out, under the same heading."""
        read = [(R.read_row(r, plan_like["columns"], self.sem, self.ctx(base))[0], r) for r in rows]
        same = constant(rows)
        read = [(f, {k: v for k, v in r.items() if k not in same}) for f, r in read if f.get(self.name)]
        return bool(read) and sum(1 for x in read if self.signs(*x)) >= VOUCH * len(read)

    def _said(self, url):
        """(result, title and headings as separate pieces, lines of its own text) of one page; empty when unreadable."""
        r = self.f.fetch(url)
        if not r.ok or not r.body:
            return None, [], []
        page = r.body.decode("utf-8", "replace")
        try:
            lines = visible_text(lhtml.fromstring(page)).split("\n")
        except (etree.ParserError, ValueError):
            lines = []
        return r, _headings(page), lines

    def proof(self, url, beside=None):
        """What a record's own page says about it when its list cannot be trusted: (facts, raws, its title and headings,
        None when the page could not be read).
        `beside` is another record's page on the same site: what both pages say is the site talking, in its buttons,
        banners and slogans, and proves nothing about either record."""
        r, heads, lines = self._said(url)
        if not r:
            return {}, {}, None
        self._frame = getattr(self, "_frame", {})
        if beside and site(beside) == site(url) and site(url) not in self._frame:
            _, h, t = self._said(beside)
            self._frame[site(url)] = {*h, *t}
        frame = self._frame.get(site(url), set())
        got, raws = page_facts(self, r.body, r.final_url or url)
        got.pop(self.name, None), got.pop("url", None)
        head = " ".join(h for h in heads if h not in frame)[:600]
        # its own text (menus and footers aside) keeps coming back to the subject
        said = [m[0] for ln in lines if ln not in frame for rx in self.ex.include for m in rx.finditer(ln)]
        return got, raws, f"{head} {said[0]}" if len(said) >= 2 else head

    def proven(self, fields, row, head):
        """The same weighing, with the page's own title in place of the list's heading."""
        return self.on_topic(fields, row, False) or (
            _any(self.ex.include, head or "") and self.on_topic(fields, row, True) and not _any(self.doubts, N.label(fields.get(self.name))))

    def backed(self, good):
        """Share of records that show any sign of the subject in their own words. With no set subject, all do."""
        if not self.ex.include:
            return 1.0
        pats = self.ex.include + self.hints
        return sum(1 for f, _, row in good if _any(pats, " ".join(
            [N.label(f.get(self.name)), N.label(f.get("description"))[:1500], urls.host(f.get("url") or "").replace("-", " ")]
            + [str(v) for v in row.values() if isinstance(v, str) and len(v) <= 30]))) / max(1, len(good))

    def topical(self, *texts):
        """The list as a whole is about our subject (its address, query or heading says so)."""
        blob = " ".join(unquote(t or "") for t in texts).replace("-", " ").replace("_", " ").replace("/", " ")
        return any(rx.search(blob) for rx in self.ex.include) if self.ex.include else True

    @staticmethod
    def over(row):
        """The record is marked finished, in a status label or a flag."""
        return any((isinstance(v, str) and len(v) <= 24 and OVER.match(v)) or
                   (v is True and set(R.tokens(k.rsplit(".", 1)[-1])) & {"closed", "ended", "past", "finished", "expired"}) for k, v in row.items())

    def read(self, rows, plan_like, base, unproven=None):
        """[(fields, raws, row)] for the records that are named, live and on topic. An undated list cannot say
        what is live: its records pass here unless marked over, and are judged once their own page is read.
        With a list for `unproven`, the page's heading counts only if its records bear it out; the records it alone
        spoke for go to that list, to be judged by their own pages."""
        undated, quiet = plan_like.get("undated"), plan_like.get("quiet")
        topical, same = plan_like["topical"], constant(rows)
        vouch = topical and (unproven is None or self.vouched(rows, plan_like, base))
        out = []
        for row in rows:
            fields, raws = R.read_row(row, plan_like["columns"], self.sem, self.ctx(base))
            if fields.get(self.name) and (quiet or (not self.over(row) if undated else self.live(fields))):
                said = {k: v for k, v in row.items() if k not in same} if same else row
                # a good list speaks for its records, but each must still show the subject somewhere of its own
                if self.on_topic(fields, said, vouch) and (unproven is None or not topical or self.signs(fields, said)):
                    out.append((fields, raws, row))
                elif topical and unproven is not None and fields.get("url") and self.on_topic(fields, row, True) and not _any(self.doubts, N.label(fields[self.name])):
                    unproven.append((fields, raws, {**row, UNPROVEN: True}))
        return out

    # ---- running a plan's requests --------------------------------------------------------------------
    def open(self, plan, req, renderer=None):
        """(rows, response JSON or page HTML) for one listing request of a plan."""
        if plan["access"] == "rendered":
            v = renderer.visit(req["url"], interact=False) if renderer else None
            return (R.html_at(v.html, v.final_url, plan["path"]), v.html) if v and v.html else ([], None)
        if plan["access"] == "watched":          # read what the page loads for itself; its call is never repeated by us
            v = renderer.visit(req["url"]) if renderer else None
            rows = self.watched(v, plan["call"], plan["path"]) if v else []
            return rows, v.html if rows else None
        if plan["access"] == "api":
            r = self.f.request(req["method"], req["url"], req.get("body"), req.get("headers"))
            data = _json(r.body)
            return ([R.flatten(x) for x in R.at_path(data, plan["path"])], data) if data is not None else ([], None)
        r = self.f.fetch(req["url"])
        if not r.ok or not r.body:
            return [], None
        page = r.body.decode("utf-8", "replace")
        if plan["access"] == "html":
            return R.html_at(page, r.final_url or req["url"], plan["path"]), page
        best = []
        for blob in R.embedded_json(page):
            got = R.at_path(blob, plan["path"])
            if len(got) > len(best) and (len(got) < 3 or self._same_shape(got, plan)):
                best = got
        return [R.flatten(x) for x in best], page

    @staticmethod
    def watched(visit, call, path):
        """Records from every answer the page got to one call. A page often asks for the same records more than once,
        each time for other fields: those are one record."""
        out = {}
        for c in visit.calls:
            if [c.method, _bare(c.url)] == call:
                for x in R.at_path(c.data, path):
                    key = next((f"{k}={x[k]}" for k in ("id", "_id", "uuid", "slug") if isinstance(x.get(k), (str, int))), None) or N.jdump(x)
                    out.setdefault(key, {}).update({k: v for k, v in x.items() if v is not None})
        return [R.flatten(x) for x in out.values()]

    @staticmethod
    def _same_shape(items, plan):
        need = [m["col"] for m in plan["columns"].values() if not (m.get("transform") or "").startswith("template:")]
        have = {k for x in items[:10] + items[-30:] for k in R.flatten(x)}
        return not need or sum(1 for c in need if c in have) >= 0.5 * len(need)

    def _state(self, url):
        r = self.f.fetch(url)
        return R.embedded_json(r.body.decode("utf-8", "replace")) if r.ok and r.body else []

    def page_object(self, url, path):
        """The record object inside a page's embedded state, at the place learned."""
        for blob in self._state(url):
            o = blob
            for part in [p for p in path.split(".") if p]:
                o = o.get(part) if isinstance(o, dict) else o[int(part)] if isinstance(o, list) and part.isdigit() and len(o) > int(part) else None
            if isinstance(o, dict) and len(o) >= 8:
                return o
        return None

    def identity(self, row, fields):
        return urls.url_key(fields["url"]) if fields.get("url") else N.label(fields.get(self.name)).lower()


def _bare(url):
    """What stays the same about a call's address: sites spread one service over numbered hosts."""
    return f"{site(url)}{urlsplit(url).path}" if not re.search(r"-?\d+\.", urls.host(url)) else urlsplit(url).path


def _any(patterns, text):
    return any(rx.search(text) for rx in patterns)


def _json(body):
    try:
        return json.loads(body) if body else None
    except ValueError:
        return None


class Learner(Site):
    def __init__(self, profile, fetcher, renderer=None, now=None, budget=180):
        super().__init__(profile, fetcher, now)
        self.r, self.budget = renderer, budget
        self.until = None            # when to stop looking further on this site
        self.refused = set()         # records already judged and turned down: not worth judging again by another route
        self.others = {urls.url_key(s["url"]) for s in profile.sources}      # read in their own right: never a stand-in for this one
        self.stay = False            # look only at the address given, not at what it links to
        self.quiet = []              # lists that are right but have nothing upcoming today

    def learn(self, url, depth=0, tried=None):
        """{"status": learned|empty|blocked|failed, "plan", "steps", "stats"}"""
        steps = []
        say = steps.append
        tried = tried if tried is not None else set()
        tried.add(urls.url_key(url))
        if depth == 0:
            self.until = time.monotonic() + self.budget
        res = self.f.fetch(url)
        page, final = (res.body.decode("utf-8", "replace") if res.body else ""), res.final_url or url
        say(f"fetched: {res.blocked or res.error or res.status}, {len(page)} characters")
        if res.blocked:
            return {"status": "blocked", "reason": res.blocked, "steps": steps}
        cands = self._from_page(page, final, "static") if page else []
        visit = None
        if self.r:
            visit = self.r.visit(final)
            say(f"opened in browser: {visit.blocked or visit.error or visit.status}, {len(visit.calls)} data calls")
            if visit.blocked and not cands:
                return {"status": "blocked", "reason": visit.blocked, "steps": steps}
            cands += self._from_calls(visit)
            if visit.html:
                cands += [c for c in self._from_page(visit.html, visit.final_url, "rendered") if c["access"] == "rendered"]
        gone = None
        if not page and (not visit or visit.error or visit.status >= 400):
            gone = res.error or visit.error or f"http_{visit.status}"
            root = "{0.scheme}://{0.netloc}/".format(urlsplit(url))
            if depth == 0 and res.error and res.error.startswith("http_4") and urls.url_key(root) not in tried:
                say(f"this address is gone ({gone}), starting from {root}")
                sub = self.learn(root, 1, tried)
                steps += ["  " + s for s in sub["steps"]]
                if sub["status"] == "learned" or self.quiet:
                    return {**self._settle(sub, steps, say), "steps": steps}
            return {"status": "failed", "reason": f"cannot be opened: {gone}"[:200], "steps": steps}
        self._urls_for(cands, [page, visit.html if visit else ""], final)
        self._visit = visit
        cands = sorted((c for c in map(self._score, cands) if c), key=lambda c: (c["undated"], -c["score"]))
        say(f"record tables that fit the schema: {len(cands)}")
        plans, ids = [], set()
        links = [] if self.stay else [u for u in self._promising(page, visit, final) if urls.url_key(u) not in tried | self.others]
        for c in cands[:6]:
            if plans and c["undated"] or self._late():
                break
            mine = {self.identity(row, f) for f, _, row in c["good"]}
            if mine <= self.refused:
                continue
            doubted = []
            if c["topical"] and not self.read(c["rows"], c, c["base"], doubted) and not self._sample_proves(doubted, say):
                self.refused |= mine
                continue
            if plans and len(mine - ids) < max(2, 0.3 * len(mine)):
                continue                       # another view of records we already have
            plan = self._prove(c, visit, say)
            if plan:
                plan["detail"] = self._learn_detail(plan, c["good"], say)
                if c["undated"] and not self._dates_in_details(plan, c["good"], say):
                    self.refused |= mine
                    continue
                plan["stats"] = {"records": len(c["rows"]), "good": len(c["good"]), "score": round(c["score"], 2)}
                plans.append(plan)
                ids |= mine
            if len(plans) >= 3:
                break
        if plans and depth == 0 and not any(p["paging"] for p in plans):     # one page only: are there sister lists?
            for link in [u for u in links if LISTY.search(urlsplit(u).path)][:3]:
                if self._late():
                    break
                say(f"this list has one page, also trying {link}")
                sub = self.learn(link, 2, tried)
                steps += ["  " + s for s in sub["steps"]]
                for p in sub.get("plans") or []:
                    recs = self.read(self.open(p, p["request"], self.r)[0], p, p["base"])
                    new = {self.identity(row, f) for f, _, row in recs} - ids
                    if new:
                        say(f"adds {len(new)} more records")
                        ids |= new
                        plans.append(p)
        if plans:
            return {"status": "learned", "plans": plans, "steps": steps}
        if depth < 2:
            for link in links[: 4 if depth == 0 else 2]:
                if len(tried) >= 8 or self._late():
                    break
                say(f"no records here, trying {link}")
                sub = self.learn(link, depth + 1, tried)
                steps += ["  " + s for s in sub["steps"]]
                if sub["status"] == "learned":
                    return {**sub, "steps": steps}
        got = {"status": "empty", "reason": self._why, "steps": steps}
        return self._settle(got, steps, say) if depth == 0 else got

    _why = "no repeated records that fit the schema"

    def _late(self):
        return self.until is not None and time.monotonic() > self.until

    def _settle(self, got, steps, say):
        """Nothing upcoming anywhere on the site. If one of its lists is the right kind, all of it in the past,
        learn that list anyway: the next announcement will appear there."""
        if got["status"] == "learned":
            return got
        for c, visit in sorted(self.quiet, key=lambda x: (-COST[x[0]["access"]], -len(x[0]["good"])))[:3]:
            plan = self._prove(c, visit, say)
            if plan:
                plan["detail"] = self._learn_detail(plan, c["good"], say)
                plan["stats"] = {"records": len(c["rows"]), "good": 0, "score": 0}
                plan.pop("quiet")
                why = f"nothing upcoming today: {len(c['good'])} records, the latest dated {c['latest']:%Y-%m-%d}"
                say(why)
                return {"status": "learned", "reason": why, "plans": [plan], "steps": steps}
        return got

    def _latest(self, good):
        ds = [N.to_aware(f[k], end_of_day=True) for f, _, _ in good for k in f
              if self.p.schema.props[k].kind in ("date", "datetime") and isinstance(f[k], str)]
        return max((d for d in ds if d), default=None)

    # ---- 1-2: candidates --------------------------------------------------------------------------------
    def _from_page(self, page, base, how):
        out = []
        topical = self.topical(base, _heading(page))
        if how == "static":
            for blob in R.embedded_json(page):
                for rs in R.json_record_sets(blob)[:12]:
                    out.append(dict(access="embedded", request={"method": "GET", "url": base}, path=rs.path, rows=rs.rows,
                                    base=base, topical=topical or self.topical(rs.path)))
        for rs in R.html_record_sets(page, base)[:25]:
            out.append(dict(access="html" if how == "static" else "rendered", request={"method": "GET", "url": base},
                            path=rs.path, rows=rs.rows, base=base, topical=topical))
        return out

    def _open_to_all(self, call, rs):
        """Does this call give the same records to anyone who asks, without the key the page sent? Asked once, plainly:
        a key is never sent by us, and a site that wants one is read only through its own page."""
        if _key_in_address(call):
            return False
        r = self.f.request(call.method, call.url, call.body, call.headers)
        data = _json(r.body)
        return data is not None and len(R.at_path(data, rs.path)) >= max(1, 0.8 * len(rs.rows))

    def _from_calls(self, visit):
        out, seen = [], set()
        for c in visit.calls:
            if c.status not in (200, 201) or "/_next/data/" in c.url:      # that address changes with every release
                continue
            for rs in R.json_record_sets(c.data)[:8]:
                key = (c.method, urlsplit(c.url)._replace(query="").geturl() if c.step else c.url, rs.path, c.body if c.method == "POST" and c.step == 0 else "")
                if key in seen:
                    continue
                if c.keyed and not self._open_to_all(c, rs):
                    call = [c.method, _bare(c.url)]
                    if (*call, rs.path) in seen:
                        continue
                    seen.add((*call, rs.path))
                    rows = self.watched(visit, call, rs.path)
                    out.append(dict(access="watched", request={"method": "GET", "url": visit.url}, watch=call, path=rs.path, rows=rows,
                                    base=visit.final_url, topical=self.topical(c.url, _heading(visit.html), visit.final_url)))
                    continue
                seen |= {key, (c.method, urlsplit(c.url)._replace(query="").geturl(), rs.path, "")}
                out.append(dict(access="api", request={"method": c.method, "url": c.url, "body": c.body}, call=c, path=rs.path,
                                rows=rs.rows, base=visit.final_url,
                                topical=self.topical(c.url, c.body or "", _heading(visit.html), visit.final_url)))
        return out

    def _urls_for(self, cands, pages, base):
        """Match columns; where a record carries no link, learn the link's pattern from the links on the page."""
        hrefs = set()
        for page in pages:
            try:
                for a in lhtml.fromstring(page or "<p/>").xpath("//a[@href]"):
                    u = urls.absolute(base, a.get("href"))
                    if u:
                        hrefs.add(u)
            except (etree.ParserError, ValueError):
                continue
        for c in cands:
            c["columns"] = R.match_columns(c["rows"], self.sem, self.ctx(c["base"]))
            for prop, cols in R.enum_columns(c["rows"], self.sem).items():
                c["columns"].setdefault(prop, {"col": cols[0], "score": 0.5, "transform": None})["also"] = cols
            if "url" in self.p.schema.props and self.name in c["columns"]:
                tpl = url_template(c["rows"], hrefs)
                have = c["columns"].get("url")
                if tpl and (not have or have["score"] < 0.9 or "template" in str(have["transform"])):
                    c["columns"]["url"] = {"col": "", "score": 0.9, "transform": "template:" + tpl}
                elif tpl:                      # the link column may be empty for some records; their page here is not
                    have["else"] = "template:" + tpl

    # ---- 3: rank ----------------------------------------------------------------------------------------
    def _score(self, c):
        cols = c["columns"]
        dated = [k for k in cols if self.p.schema.props[k].kind in ("date", "datetime")]
        if self.name not in cols or ("url" in self.p.schema.props and "url" not in cols and not self.p.undated):
            return None
        # where nothing needs a date, a list that gives only names and links is what has to prove itself: menus look like that
        c["undated"] = not any(k in cols for k in self.rich) if self.p.undated else not dated
        if c["undated"] and "url" not in cols:
            return None
        if c["undated"] and len(c["rows"]) < 3:
            return None
        flags = {k for r in c["rows"][:20] for k, v in r.items() if isinstance(v, bool)}
        c["topical"] = c["topical"] or self.topical(*{k for r in c["rows"][:20] for k in r if k not in flags and "/" not in k})
        good = self.read(c["rows"], c, c["base"])
        if c["topical"] and len(good) >= 8 and self.backed(good) < 0.15:     # the heading claims it, the records do not
            c["topical"] = False
            good = self.read(c["rows"], c, c["base"])
        if not good and dated:
            self._remember_quiet(c)
        # one live record in a long table is normal for a list kept newest first, and a fluke in a table we barely understand
        if not good or (len(good) < 2 and len(c["rows"]) > 8 and not (dated and c["topical"] and len(cols) >= 5)):
            return None
        fill = sum(1 for f, _, _ in good for k in self.rich if k in f) / (len(good) * max(1, len(self.rich)))
        trust = sum(m["score"] for m in cols.values()) / len(cols)
        c["good"], c["fill"] = good, fill
        if c["undated"] and (self.backed(good) < 0.3 or (not c["topical"] and len(good) < 3)):
            return None             # off a page about something else, only records that name the subject themselves got here
        c["score"] = math.log2(1 + len(good)) * (0.3 + fill) * trust * COST[c["access"]]
        return c

    def _remember_quiet(self, c):
        """A dated list about our subject with nothing upcoming, unless the site itself calls it an archive."""
        if c["access"] == "rendered" or ARCHIVE.search(c["path"].rsplit(".", 1)[-1]) or ARCHIVE.search(urlsplit(c["request"]["url"]).path):
            return
        good = self.read(c["rows"], {**c, "quiet": True}, c["base"])
        latest = self._latest(good)
        if len(good) >= 3 and latest and self.backed(good) >= 0.3 and (self.now - latest).days <= 550:
            self.quiet.append(({**c, "good": good, "latest": latest, "quiet": True}, self._visit))
        elif len(good) >= 3 and latest:
            self._why = f"{len(good)} records read, none upcoming: the latest is dated {latest:%Y-%m-%d}"
        elif len(c["rows"]) >= 5 and self._why == Learner._why:
            self._why = f"a dated list of {len(c['rows'])} records was read, but too few are about the subject"

    # ---- 4: prove it, then page it --------------------------------------------------------------------------
    def _prove(self, c, visit, say):
        plan = {"version": PLAN_VERSION, "access": c["access"], "request": c["request"], "path": c["path"], "base": c["base"],
                "columns": c["columns"], "topical": c["topical"], "undated": c["undated"], "quiet": c.get("quiet"), "paging": None,
                "fill": {k: round(sum(1 for f, _, _ in c["good"] if k in f) / len(c["good"]), 2) for k in c["columns"]}}
        if c["access"] == "watched":
            plan["call"] = c["watch"]
        where = f"{c['access']} {c['request']['method']} {c['request']['url'][:110]}"
        if c["access"] == "api":
            names = {N.label(f[self.name]) for f, _, _ in c["good"]}
            plain = {"Content-Type": c["call"].headers.get("content-type", "application/json")} if c["request"].get("body") else {}
            data = None
            for headers in (plain, c["call"].headers):      # the page's own non-private headers only if plain ones fail
                plan["request"] = {**c["request"], "headers": headers}
                rows, data = self.open(plan, plan["request"])
                if {N.label(f[self.name]) for f, _, _ in self.read(rows, plan, c["base"])} & names:
                    break
            else:
                say(f"could not replay {where}")
                return None
            say(f"replays without a browser: {where} -> {len(c['good'])} good of {len(c['rows'])}")
            plan["paging"] = self._page_api(plan, c, rows, data, visit)
        else:
            if c["access"] not in ("rendered", "watched"):
                again = self.read(self.open(plan, plan["request"])[0], plan, c["base"])
                if not {N.label(f[self.name]) for f, _, _ in again} & {N.label(f[self.name]) for f, _, _ in c["good"]}:
                    say(f"could not read it a second time: {where}")
                    return None
            say(f"using {where} -> {len(c['good'])} good of {len(c['rows'])}")
            if c["access"] not in ("rendered", "watched"):
                plan["paging"] = self._page_html(plan, c)
        say(f"next page: {json.dumps(plan['paging']) if plan['paging'] else 'none found (one page)'}")
        return plan

    def _sample_proves(self, doubted, say):
        """The heading names the subject and the records do not: read a few of their pages before believing it."""
        step = max(1, len(doubted) // 4)
        some = doubted[::step][:4]
        ok = sum(self.proven({**got, **f}, row, head) for f, _, row in some for got, _, head in [self.proof(f["url"], next((g["url"] for g, _, _ in some if g["url"] != f["url"]), None))])
        say(f"only the page's heading names the subject; {ok} of {len(some)} records' own pages do")
        return ok * 2 >= max(1, len(some))

    def _ids(self, rows):
        col = None
        out = set()
        for r in rows:
            col = col or next((k for k in r if k.rsplit(".", 1)[-1].lower() in ("id", "uuid", "slug", "url", "_id")), None)
            out.add(str(r.get(col)) if col and r.get(col) is not None else N.jdump(r)[:300])
        return out

    def _new_page(self, plan, req, seen):
        rows, data = self.open(plan, req)
        ids = self._ids(rows)
        return bool(ids) and len(ids - seen) >= 0.5 * len(ids)

    def _page_api(self, plan, c, rows, data, visit):
        req, seen = plan["request"], self._ids(rows)
        for path, v in scalars(data):                             # the answer names the next address itself
            if isinstance(v, str) and "next" in path.lower() and re.match(r"https?://|/", v) and self._new_page(plan, {**req, "url": urls.absolute(req["url"], v)}, seen):
                return {"type": "next_url", "path": path}
        mine = params(req)
        key0 = (req["method"], urlsplit(req["url"]).path)
        same = [x for x in (visit.calls if visit else []) if (x.method, urlsplit(x.url).path) == key0 and R.at_path(x.data, plan["path"])]
        tries = []
        for other in same:                                        # what changed when the page asked for more
            theirs = params({"url": other.url, "body": other.body})
            for k, v in theirs.items():
                a, b = mine.get(k), v
                if a == b:
                    continue
                if _num(b) is not None and (_num(a) is not None or a is None):
                    lead = k[1].rsplit(".", 1)[-1]
                    first = _num(a) if a is not None else (0 if OFFSET_KEY.match(lead) else 1)
                    if 0 < _num(b) - first <= 200 and not SIZE_KEY.match(lead) and not re.search(r"filter|sort|type|id$|time", lead, re.I):
                        tries.append({"type": "param", "where": k[0], "key": k[1], "start": first, "step": _num(b) - first})
                elif isinstance(b, str) and len(b) > 3:
                    src = next((p for x in same for p, sv in scalars(x.data) if str(sv) == b), None)
                    if src:
                        tries.append({"type": "cursor", "where": k[0], "key": k[1], "path": src})
        size = next((_num(v) for k, v in mine.items() if SIZE_KEY.match(k[1].rsplit(".", 1)[-1]) and _num(v)), None) or len(rows)
        for k, v in mine.items():                                 # nothing was watched changing: use what the names say
            lead = k[1].rsplit(".", 1)[-1]
            if PAGE_KEY.match(lead) and _num(v) is not None:
                tries.append({"type": "param", "where": k[0], "key": k[1], "start": _num(v), "step": 1})
            elif OFFSET_KEY.match(lead) and _num(v) is not None:
                tries.append({"type": "param", "where": k[0], "key": k[1], "start": _num(v), "step": size})
        if not any(PAGE_KEY.match(k[1].rsplit(".", 1)[-1]) for k in mine) and req["method"] == "GET":
            tries.append({"type": "param", "where": "query", "key": "page", "start": 1, "step": 1})
        done = []
        for t in tries:
            if t in done:
                continue
            done.append(t)
            nxt = next_request(plan, t, req, data, 1)
            if nxt and self._new_page(plan, nxt, seen):
                return t
        return None

    def _page_html(self, plan, c):
        req = plan["request"]
        rows, page = self.open(plan, req)
        seen = self._ids(rows)
        try:
            links = [urls.absolute(req["url"], a.get("href")) for a in lhtml.fromstring(page or "<p/>").xpath("//a[@href]|//link[@rel='next']")]
        except (etree.ParserError, ValueError):
            links = []
        here = urlsplit(req["url"])
        tries = []
        for u in filter(None, links):
            q = urlsplit(u)
            if q.hostname != here.hostname:
                continue
            for k, v in parse_qsl(q.query):
                if (PAGE_KEY.match(k) or OFFSET_KEY.match(k)) and q.path.rstrip("/") == here.path.rstrip("/") and _num(v):
                    tries.append({"type": "param", "where": "query", "key": k, "start": 1 if PAGE_KEY.match(k) else 0,
                                  "step": 1 if PAGE_KEY.match(k) else _num(v)})
            m = re.match(rf"^{re.escape(here.path.rstrip('/'))}/(page/|page-|p/)?2/?$", q.path)
            if m:
                tries.append({"type": "path", "pattern": q.path.replace("2", "{n}", 1) if q.path.count("2") == 1 else
                              here.path.rstrip("/") + "/" + (m[1] or "") + "{n}/", "start": 1, "step": 1})
        try:                                 # the page's own 'next' link, wherever it leads
            ahead = lhtml.fromstring(page or "<p/>").xpath("//link[@rel='next']/@href | //a[@rel='next']/@href | //*[contains(concat(' ', @class, ' '), ' next ')]//a/@href"
                                                           " | //a[translate(normalize-space(.), 'NEXT›»→ ', 'next')='next']/@href")
        except (etree.ParserError, ValueError):
            ahead = []
        for q in map(urlsplit, filter(None, (urls.absolute(req["url"], a) for a in ahead[:3]))):
            if q.hostname == here.hostname and not q.query and len(re.findall(r"(?<!\d)2(?!\d)", q.path)) == 1:
                tries.insert(0, {"type": "path", "pattern": re.sub(r"(?<!\d)2(?!\d)", "{n}", q.path), "start": 1, "step": 1})
        tries.append({"type": "param", "where": "query", "key": "page", "start": 1, "step": 1})
        done = []
        for t in tries:
            if t not in done and len(done) < 4:
                done.append(t)
                if self._new_page(plan, next_request(plan, t, req, None, 1), seen):
                    return t
        return None

    # ---- 5: details ----------------------------------------------------------------------------------------
    def _learn_detail(self, plan, good, say):
        """Where one record's full facts live: a data call keyed by one of its columns, else its own page."""
        linked = [(f, row) for f, _, row in good if f.get("url")]
        if not linked:
            return None
        if len(linked) > 1 and len({site(f["url"]) for f, _ in linked}) > 0.5 * len(linked):
            say("details: each record has its own site, read page by page")
            return {"access": "page"}
        f0, row0 = linked[0]
        obj_path = next((p for p in map(lambda b: find_object(b, N.label(f0[self.name])), self._state(f0["url"])) if p is not None), None)
        if obj_path is not None:
            objs = [R.flatten(o) for o in (self.page_object(f["url"], obj_path) for f, _ in linked[:4]) if o]
            cols, gain = self._detail_columns(objs, f0["url"], plan)
            if len(objs) >= min(2, len(linked)) and gain:
                say(f"details: state inside each record's page adds {', '.join(sorted(gain))}")
                return {"access": "embedded", "path": obj_path, "columns": cols}
        visit = self.r.visit(f0["url"], interact=False) if self.r else None
        for call in visit.calls if visit and not visit.blocked else []:
            obj_path = find_object(call.data, N.label(f0[self.name]))
            tpl = call_template(call, row0) if obj_path is not None and not (call.keyed and _key_in_address(call)) and "/_next/data/" not in call.url else None
            if not tpl:
                continue
            objs = []
            for _, row in linked[:4]:
                o = self.detail_object({"request": tpl, "path": obj_path}, row)
                if o is not None:
                    objs.append(R.flatten(o))
            if len(objs) < min(2, len(linked)):
                continue
            cols, gain = self._detail_columns(objs, f0["url"], plan)
            if gain:
                say(f"details: {tpl['method']} {tpl['url'][:100]} adds {', '.join(sorted(gain))}")
                return {"access": "api", "request": tpl, "path": obj_path, "columns": cols}
        say("details: read from each record's page")
        return {"access": "page"}

    def detail_object(self, detail, row):
        return detail_object(self.f, detail, row)

    def _dates_in_details(self, plan, good, say):
        """An undated list is worth keeping if its records' own pages date them and at least one is still to come."""
        h = Harvest(self.p, self.f, self.now)
        step = max(1, len(good) // 6)
        if self.p.undated:
            some = good[::step][:6]
            told = [{k for k in h.detail(plan, f, row)[0] if k in self.rich} for f, _, row in some]
            need = set(self.p.admission["must_have"]) & set(self.rich)
            ok = sum(1 for t in told if t and need <= t)
            say(f"the list gives only names; {ok} of {len(some)} records' own pages say the rest")
            return ok * 2 >= len(some)
        dated = live = 0
        for f, _, row in good[::step][:6]:
            extra = h.detail(plan, f, row)[0]
            dated += any(self.p.schema.props[k].kind in ("date", "datetime") for k in extra if k in self.p.schema.props)
            live += self.live({k: v for k, v in extra.items() if k in self.p.schema.props})
        say(f"the list gives no dates; {dated} of {len(good[::step][:6])} records' own pages do, {live} still to come")
        return live > 0

    def _detail_columns(self, objs, base, plan):
        cols = R.match_columns(objs, self.sem, self.ctx(base)) if objs else {}
        for prop, cs in R.enum_columns(objs, self.sem).items():
            cols.setdefault(prop, {"col": cs[0], "score": 0.5, "transform": None})["also"] = cs
        cols = {k: v for k, v in cols.items() if k not in (self.name, "url")}
        return cols, [k for k in cols if plan["fill"].get(k, 0) < 0.9]

    # ---- 6: where to look next -----------------------------------------------------------------------------
    def _promising(self, page, visit, base):
        """Same-site links that name the subject, list-like ones first (short, plural, not one record's page)."""
        scored = {}
        for doc in (page, visit.html if visit else ""):
            try:
                root = lhtml.fromstring(doc or "<p/>")
            except (etree.ParserError, ValueError):
                continue
            for a in root.xpath("//a[@href]"):
                u = urls.absolute(base, a.get("href"))
                if not u or site(u) != site(base) or urls.url_key(u) == urls.url_key(base):
                    continue
                path = unquote(urlsplit(u).path)
                if LANG.sub("/", path).rstrip("/") == LANG.sub("/", urlsplit(base).path).rstrip("/"):
                    continue                   # the same page in another language
                text = " ".join(a.text_content().split())[:60]
                probe = f"{text} {path}".replace("-", " ").replace("/", " ")
                on_it = any(rx.search(probe) for rx in self.ex.include) if self.ex.include else LISTY.search(urlsplit(u).path)
                if not on_it or self.ex.exclude_hit(probe):
                    continue
                listy = bool(LISTY.search(path))
                scored[urls.url_key(u)] = (path.count("/") * 2 + len(path) / 20 - 4 * listy
                                           - 2 * bool(re.search(r"upcoming|open|all|explore|browse|find", probe, re.I)), u)
        # many addresses side by side under one folder are the records themselves, not lists of them: one sample will do
        folder = Counter(urlsplit(u).path.rstrip("/").rsplit("/", 1)[0] for _, u in scored.values())
        out, sampled = [], set()
        for _, u in sorted(scored.values()):
            f = urlsplit(u).path.rstrip("/").rsplit("/", 1)[0]
            if f and folder[f] >= 4:
                if f in sampled:
                    continue
                sampled.add(f)
            out.append(u)
        return out


def _headings(page):
    """The title, the first heading and the summary of a page, each on its own."""
    m = re.search(r"<title[^>]*>(.*?)</title>", page or "", re.I | re.S)
    h = re.search(r"<h1[^>]*>(.*?)</h1>", page or "", re.I | re.S)
    d = re.search(r"<meta[^>]+name=[\"']description[\"'][^>]*content=[\"']([^\"']{10,300})", page or "", re.I)
    return [" ".join(R.TAGS.sub(" ", x[1]).split()) for x in (m, h, d) if x]


def _heading(page):
    return " ".join(_headings(page))[:600]


def _num(v):
    try:
        return int(v) if not isinstance(v, bool) else None
    except (TypeError, ValueError):
        return None


def next_request(plan, paging, req, data, n):
    """The request for page n (0 is the first), or None when the answer says there are no more."""
    if not paging:
        return None
    if paging["type"] == "param":
        return set_param(req, paging["where"], paging["key"], paging["start"] + n * paging["step"])
    if paging["type"] == "path":
        p = urlsplit(req["url"])
        return {**req, "url": urlunsplit((p.scheme, p.netloc, paging["pattern"].replace("{n}", str(paging["start"] + n)), p.query, ""))}
    v = lookup(data, paging["path"]) if isinstance(data, dict) else None
    if not v:
        return None
    return {**req, "url": urls.absolute(req["url"], v)} if paging["type"] == "next_url" else set_param(req, paging["where"], paging["key"], v)


def constant(rows):
    """Columns that say the same of every record: they describe the list, and prove nothing about one of its records."""
    if len(rows) < 5:
        return set()
    n = Counter((k, str(v)) for r in rows for k, v in r.items() if not isinstance(v, list))
    return {k for (k, _), m in n.items() if m >= 0.95 * len(rows)}


def url_template(rows, hrefs):
    """'https://{slug}.example.com/' from the links on the page and the values in the records. Needs two records to agree."""
    votes = defaultdict(set)
    cols = Counter(k for r in rows for k in r)
    keyish = set()
    for col, n in cols.items():
        vals = [r[col] for r in rows if col in r]
        if n >= 0.8 * len(rows) and len({str(v) for v in vals}) >= 0.95 * n and all(
                isinstance(v, (str, int)) and not isinstance(v, bool) and re.fullmatch(r"/?[\w.~%-][\w./~%-]{2,159}", str(v)) for v in vals):
            keyish.add(col)
    for i, row in enumerate(rows[:R.MAX_ITEMS]):
        for col in keyish & set(row):
            v = str(row[col])
            for h in hrefs:
                at = h.find(v)
                if at >= 7 and h.count(v) == 1 and not h[at - 1].isalnum() and (at + len(v) == len(h) or not h[at + len(v)].isalnum()):
                    if v in urlsplit(h).path:
                        h = h.split("?")[0]             # the record is named in the path; the rest says where the link stood
                    tpl = h.replace(v.strip("/"), "{" + col + "}")
                    votes[tpl].add(i)
    votes = {t: s for t, s in votes.items() if len(s) >= 2}
    return max(votes, key=lambda t: (len(votes[t]), -len(t))) if votes else None


def call_template(call, row):
    """The detail call with this record's own id or slug replaced by its column: {'url': '.../item/{id}'}"""
    for col, v in sorted(row.items(), key=lambda kv: -len(str(kv[1]))):
        if isinstance(v, (bool, list)) or not re.fullmatch(r"[\w./-]{3,160}", str(v)):
            continue
        parts = [str(v)] + ([str(v).rsplit("/", 1)[-1]] if "/" in str(v) else [])
        for val, key in zip(parts, (col, col + "|last")):
            rx = re.compile(rf"(?<![A-Za-z0-9]){re.escape(val)}(?![A-Za-z0-9])")
            if rx.search(call.url):
                return {"method": call.method, "url": rx.sub("{" + key + "}", call.url), "body": call.body, "headers": {}}
            if call.body and rx.search(call.body):
                return {"method": call.method, "url": call.url, "body": rx.sub("{" + key + "}", call.body),
                        "headers": {"Content-Type": call.headers.get("content-type", "application/json")}}
    return None


def _key_in_address(call):
    return any(KEYED.search(k) for k, _ in parse_qsl(urlsplit(call.url).query, keep_blank_values=True)) or bool(call.body and KEYED.search(call.body[:2000]))


def detail_object(fetcher, detail, row):
    """One record's full data object, or None."""
    def fill(t):
        def sub(m):
            col, _, last = m[1].partition("|")
            v = str(row.get(col) or "")
            return v.rsplit("/", 1)[-1] if last else v
        return re.sub(r"\{([\w.\[\]]+(?:\|last)?)\}", sub, t) if t else t
    q = detail["request"]
    r = fetcher.request(q["method"], fill(q["url"]), fill(q.get("body")), q.get("headers"))
    data = _json(r.body)
    for part in [p for p in detail["path"].split(".") if p]:
        data = data.get(part) if isinstance(data, dict) else data[int(part)] if isinstance(data, list) and part.isdigit() and len(data) > int(part) else None
    return data if isinstance(data, dict) else None


def find_object(data, name, path="", depth=0):
    """Path of the biggest object that carries this record's name as one of its own values."""
    best = None
    if depth > 6:
        return None
    if isinstance(data, dict):
        if len(data) >= 8 and any(isinstance(v, str) and N.clean(v) == name for v in data.values()):
            return path
        for k, v in data.items():
            if isinstance(v, (dict, list)):
                best = find_object(v, name, f"{path}.{k}" if path else str(k), depth + 1)
                if best is not None:
                    return best
    elif isinstance(data, list):
        for i, v in enumerate(data[:5]):
            best = find_object(v, name, f"{path}.{i}" if path else str(i), depth + 1)
            if best is not None:
                return best
    return best


# ---- reading one record's own page ----------------------------------------------------------------------
def the_one(s, cands, root, url):
    """Of the records a page describes, the one it is about: the only one, or the one whose name is the page's heading.
    Several days of one name: the next to come."""
    if len(cands) < 2:
        return cands[0] if cands else None
    if root is None:
        return None
    head = match.name_key(heading(root))
    same = [c for c in cands if head and match.name_key(N.label(c.fields.get(s.name))) == head]
    if not same:
        same = [c for c in cands if c.url and urls.url_key(c.url) == urls.url_key(url)]
        if len({match.name_key(N.label(c.fields.get(s.name))) for c in same}) > 1:
            return None
    ahead = [c for c in same if s.live(c.fields)] or same
    return min(ahead, key=lambda c: str(c.fields.get("startDate") or "9")) if ahead else None


def of_another(name, its_name, its_url, url):
    """A page may describe the other editions of its event: that one has a page of its own on this site and does not carry this name in full."""
    words = lambda x: set(re.findall(r"\w{3,}", N.label(x).lower()))      # noqa: E731
    here, there = (urls.url_key(x or "").split("?")[0].rstrip("/") for x in (url, its_url))
    if not its_url or here == there or urls.host(url) != urls.host(str(its_url)) or here.startswith(there) or there.startswith(here):
        return False
    return not words(name) <= words(its_name)


def marked_up(s, body, url, name):
    """({prop: value}, {prop: raw}) from the schema.org markup of the record's own page, when it is about this name."""
    doc = Doc(url=url, final_url=url, content_type="text/html", body=body)
    try:
        root = lhtml.fromstring(body.decode("utf-8", "replace"))
    except (etree.ParserError, ValueError):
        return {}, {}
    cands = [c for c in s.ex.from_document(doc, {"include": []})
             if any(e.get("method") in ("jsonld", "microdata", "rdfa") for e in c.evidence.values())]
    cands = [c for c in cands if not of_another(name, c.fields.get(s.name), c.url or c.fields.get("url"), url)]
    own = the_one(s, cands, root, url)
    words = lambda x: set(re.findall(r"\w{3,}", N.label(x).lower()))      # noqa: E731
    a, b = words(own.fields.get(s.name)) if own else set(), words(name)
    if not own or (a and b and len(a & b) < 0.5 * min(len(a), len(b))):
        return {}, {}
    return dict(own.fields), {k: str(own.evidence.get(k, {}).get("raw"))[:300] for k in own.fields}


def page_facts(s: Site, body, url):
    """({prop: value}, {prop: raw}) a record's own page states: structured data, 'label: value' lines, and
    labels standing on the line above their value (how most templates print them)."""
    doc = Doc(url=url, final_url=url, content_type="text/html", body=body)
    fields, raws = {}, {}
    cands = s.ex.from_document(doc, {"include": []})
    try:
        root = lhtml.fromstring(body.decode("utf-8", "replace"))
    except (etree.ParserError, ValueError):
        root = None
    own = the_one(s, cands, root, url)
    if own:
        for k, v in own.fields.items():
            fields[k], raws[k] = v, str(own.evidence.get(k, {}).get("raw"))[:300]
    if root is None:
        return fields, raws
    lines = visible_text(root).split("\n")[:1500]
    ctx = s.ctx(url)
    for prop, spec in s.p.schema.props.items():
        rule = s.p.rules.get(prop) or {}
        learned = rule.get("labels")                          # where a person's corrections showed it to stand: surer than the markup
        if (prop in fields and not learned) or (prop in (s.name, "url", "description") and not learned) or spec.enum or not (learned or rule.get("aliases")):
            continue
        labels = [a.lower() for a in learned or rule["aliases"]]
        for i, line in enumerate(lines):
            head, colon, rest = line.partition(":")
            if colon and rest.strip() and len(head) <= 40 and head.lower().strip(" ?*") in labels:
                said = rest.strip()                               # 'Team size: 2-4'
            elif len(line) <= 40 and line.lower().strip(" :?*") in labels and i + 1 < len(lines):
                said = lines[i + 1]                               # the label on one line, the value on the next
            else:
                continue
            v = s.sem.value(prop, prop, said[:300], ctx)
            if v is not None and not (spec.kind == "text" and (len(str(v)) > 160 or said.lower().strip(" :?*") in labels)):
                fields[prop], raws[prop] = v, f"{head.strip()}: {said[:200]}"
                break
    if set(s.sem.means) - set(fields):          # labels in other words than the profile's, told by what they mean
        pairs = [(h.strip(), t.strip()) for h, c, t in (ln.partition(":") for ln in lines) if c and t.strip() and 2 < len(h.strip()) <= 40]
        for el in root.xpath("//dt | //tr[count(*)=2]/*[1]")[:200]:
            nxt = el.getnext()
            if nxt is not None:
                pairs.append((" ".join(el.text_content().split()).strip(" :"), " ".join(nxt.text_content().split())))
        is_what = s.sem.guess([h.lower() for h, _ in pairs if h and len(h) <= 40][:120])
        for h, t in pairs:
            prop = is_what.get(h.lower())
            if prop and prop not in fields and not s.p.schema.props[prop].enum:
                v = s.sem.value(prop, prop, t[:300], ctx)
                if v is not None and not (s.p.schema.props[prop].kind == "text" and len(str(v)) > 200):
                    fields[prop], raws[prop] = v, f"{h}: {t[:200]}"
    if signup.LINK in s.p.schema.props and signup.LINK not in fields:
        link, said = signup.button(root, url)
        if link:
            fields[signup.LINK], raws[signup.LINK] = link, said
    return fields, raws


# ---- harvesting -----------------------------------------------------------------------------------------
class Harvest(Site):
    """Run a learned plan. Yields candidates; never needs a browser unless the plan says so."""
    def listing(self, plan, max_pages=40, renderer=None):
        """(records, stats): every live, on-topic record the plan's pages give."""
        req, seen, got, idle = plan["request"], set(), {}, 0
        stats = Counter()
        n, cur, data = 0, req, None
        until = getattr(self, "until", None)      # when this site's time is up
        max_pages = min(max_pages, 4) if plan.get("undated") and not self.p.undated else max_pages      # newest first; each record costs a request
        while cur and n < max_pages:
            if n and until and time.monotonic() > until:
                stats["cut_short"] = 1
                break
            rows, data = self.open(plan, cur, renderer)
            stats["pages"] += 1
            stats["rows"] += len(rows)
            if n and data is None:              # no answer is not an empty page: the list goes on, we do not know how far
                stats["cut_short"] = 1
            ids = {N.jdump(r)[:400] for r in rows}
            if not ids - seen:
                break
            seen |= ids
            doubted = []
            good = self.read(rows, plan, plan["base"], doubted)
            stats["doubted"] += len(doubted)
            for f, raws, row in good + doubted:
                got.setdefault(self.identity(row, f), (f, raws, row))
            idle = 0 if good else idle + 1
            if idle >= 3:            # three pages running of nothing live and on topic: the rest is the past, or padding
                break
            n += 1
            cur = next_request(plan, plan.get("paging"), req, data, n)
        stats["kept"] = len(got)
        return list(got.values()), stats

    def drifted(self, plan, records, stats):
        """The output no longer looks like what was learned."""
        if not stats["rows"]:
            return "no records at the learned place"
        if not records:
            return None             # records, but none live: a quiet site, not a broken plan
        for prop, was in plan["fill"].items():
            if was >= 0.8 and prop in (self.name, "url", "startDate", "endDate"):
                if sum(1 for f, _, _ in records if prop in f) < 0.4 * len(records):
                    return f"{prop} went from {was:.0%} filled to almost none"
        return None

    def _allowed(self, columns):
        """A plan learned before a profile rule was added still obeys it."""
        return {k: m for k, m in columns.items() if not self.sem.barred(k, m["col"])}

    def detail(self, plan, fields, row):
        """Extra facts for one record from its detail call or its page: ({prop: value}, {prop: raw}, url)."""
        d, url = plan.get("detail") or {}, fields.get("url")
        if d.get("access") == "api":
            o = detail_object(self.f, d, row)
            if o is None:
                return {}, {}, None
            got, raws = R.read_row(R.flatten(o), self._allowed(d["columns"]), self.sem, self.ctx(url))
            for k, n in facts.counted(self.p, o).items():        # the list itself is surer than a number beside it
                got[k], raws[k] = n, f"{n} listed"
            for k, (v, said) in facts.summed(self.p, o).items():
                if not got.get(k) and not fields.get(k):
                    got[k], raws[k] = v, said
            more, said = facts.told(self.p, o, {**fields, **got})
            got.update(more), raws.update(said)
            more, said = facts.held(self, o, {**fields, **got}, self.ctx(url))
            got.update(more), raws.update(said)
            known = fields.get("startDate") and not facts.posted(o, fields["startDate"], self.ctx(url))      # the list knows the day
            sure = {k for k in more if k != facts.STATUS and not (more.get(facts.STATUS) and k == "startDate" and known)}
            if got.get(facts.STATUS) and known:
                got.pop(facts.STATUS)
            got = {k: v for k, v in got.items() if v is not None}
            more, said = facts.statuses(self.p, facts.text_lines(o), {**fields, **got} if known else {**{k: v for k, v in fields.items() if k != "startDate"}, **got})
            got.update(more), raws.update(said)
            if got.get("location") and "location" in d["columns"]:
                whole = facts.place(o, d["columns"]["location"]["col"], got["location"])
                sure |= {"location"} if whole != got["location"] else set()
                got["location"] = whole
            if sure:
                got[SURE] = sorted(sure)            # known better here than on the list
            return got, raws, url
        if d.get("access") not in ("page", "embedded") or not url:
            return {}, {}, None
        got, raws = {}, {}
        o = self.page_object(url, d["path"]) if d["access"] == "embedded" else None
        if o is not None:
            got, raws = R.read_row(R.flatten(o), self._allowed(d["columns"]), self.sem, self.ctx(url))
        r = self.f.fetch(url)
        if r.ok and r.body:
            at = r.final_url or url
            if o is None:
                got, raws = page_facts(self, facts.trim(r.body.decode("utf-8", "replace")).encode(), at)
            more, said = facts.fill(self, r.body, at, fields.get(self.name) or "", {**got, **{k: v for k, v in fields.items() if k not in facts.said_as(self.p, "prose")}})
            got, raws = {**got, **more}, {**raws, **said}
            if o is not None:                          # app state was read; the markup beside it says more
                more, said = marked_up(self, r.body, at, fields.get(self.name) or "")
                got, raws = {**{k: v for k, v in more.items() if k not in fields or self.p.schema.props[k].stated}, **got}, {**said, **raws}
            got.pop(self.name, None), got.pop("url", None)
        return got, raws, r.final_url or url

    def candidate(self, fields, raws, plan_host, key, prefix="site"):
        ev = {k: {"raw": raws.get(k), "method": "learned"} for k in fields}
        return Candidate(dict(fields), ev, source_id=f"{prefix}:{plan_host}|{key}", url=fields.get("url"))
