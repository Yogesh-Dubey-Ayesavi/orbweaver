"""Walk whole sites: every address a site's sitemaps and links give, the likeliest pages first.

A learned list shows what a site chooses to put on one page. This finds the rest:
  1. sitemaps: the ones robots.txt names, else the usual addresses; indexes are opened, .gz too;
  2. links: every page read gives its own links, so pages no sitemap names are found as well;
  3. the queue is kept per site in `site_pages`, so each run goes on where the last one stopped, and a page is read
     again only when its kind calls for it (a list soon, a live record in days, an old article hardly ever);
  4. what to read next is learned while reading: addresses of one shape (/events/*) that give records move up, a
     shape that gives nothing moves down;
  5. a page that describes exactly one live record on our subject becomes an observation like any other, and passes
     the same matching and the same door (admit.py). Links off the site to a record's own website are read one deep.
No site has rules of its own here. A site that refuses us is left alone for the rest of the run.
"""
import hashlib
import re
import threading
import time
import zlib
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from urllib.parse import parse_qsl, unquote, urlsplit

from lxml import etree, html as lhtml

from . import admit, records as R, signup, urls
from . import normalize as N
from .discover import PAGE_PARAM, SKIP_EXT
from .extract import heading, visible_text
from .ingest import expire, ingest, sweep
from .fetch import Doc
from .learn import LISTY, Harvest, _any, _headings, detail_object, find_object, page_facts, site
from .store import J, register_profile

GUESSES = ("/sitemap.xml", "/sitemap_index.xml", "/sitemap-index.xml", "/wp-sitemap.xml", "/sitemap.xml.gz", "/sitemap")
MAX_MAPS, MAX_ADDRESSES, MAX_UNPACKED = 40, 60_000, 60_000_000
KEEP = 6000                 # addresses remembered per site from one reading of its sitemaps, best first
JUNK = re.compile(r"/(?:log-?in|sign-?in|sign-?up|log-?out|auth|oauth|account|accounts|cart|checkout|privacy[\w-]*|terms[\w-]*|cookies?[\w-]*|legal|"
                  r"password|wp-admin|wp-json|wp-login\.php|feed|rss|embed|print|share|cdn-cgi|api|_next|static|assets|unsubscribe|author|user|users|"
                  r"profile|u|employer|employers|refund[\w-]*|careers?|press|pricing|help|support|faqs?|contact[\w-]*|about[\w-]*)(?:/|$)", re.I)
DULL_MAP = re.compile(r"image|video|author|users?\b|profile|employer|localized|topic|tag|categor|product|compan", re.I)
LANGS = re.compile(r"^/(?:es|fr|de|pt|nl|ru|ja|ko|zh|pl|tr|ar|sv|cs)(?:-\w+)?/")
YEAR = re.compile(r"(?<!\d)(20[12]\d)(?!\d)")
DATEISH = re.compile(r"\b20[2-4]\d\b|\b\d{1,2}[/-]\d{1,2}[/-]\d{2,4}\b")
AGAIN = {"record": 3, "list": 1, "page": 21, "past": 365, "gone": 90, "outside": 30, "shell": 14}       # days until a page is read again
REFUSALS = 4                # this many refusals running: the site does not want us now
PATIENCE = 12               # pages of one shape without a record before it moves down
DEAD_SHAPE = 20             # ... and before it is left alone, this run and the next ones, unless it gives one
DRY = 40                    # pages of a site read without a single record: stop, and let it rest
NAMED = 12.0                # rank of an address a list's own markup names as a live record
REST = 14                   # days a dry site rests before its walk goes on


def when(text):
    try:
        return N.to_aware((text or "").strip()) if text else None
    except (ValueError, TypeError):
        return None


def shape(url):
    """What addresses of one template share: '/events/*', or '*.host' for sites that give each record a subdomain."""
    p = urlsplit(url)
    host, home = p.hostname or "", site(url)
    parts = [x for x in p.path.split("/") if x]
    if not parts:
        return f"*.{home}/" if host not in (home, "www." + home) else "/"
    head = [re.sub(r"\d+", "#", x) if not re.search(r"\d{3,}|[-_].*[-_]", x) else "*" for x in parts[:-1]]
    return f"{'' if host in (home, 'www.' + home) else host}/{'/'.join(head)}{'/' if head else ''}*"


class Sitemaps:
    """Every address a site's sitemaps hold, as [(url, last changed or None)]."""
    def __init__(self, fetcher, wanted=lambda name: False):
        self.f, self.wanted, self.read = fetcher, wanted, []

    def _get(self, url):
        r = self.f.request("GET", url, headers={"Accept": "application/xml, text/xml, text/plain, */*"})
        body = r.body or b""
        if body[:2] == b"\x1f\x8b":
            try:
                body = zlib.decompressobj(31).decompress(body, MAX_UNPACKED)       # never unpack more than this
            except zlib.error:
                return b""
        return body

    def all(self, origin):
        named = re.findall(r"(?im)^\s*sitemap:\s*(\S+)", self._get(origin + "/robots.txt").decode("utf-8", "replace"))
        todo = [(u, None) for u in dict.fromkeys(filter(None, (urls.absolute(origin, x) for x in named)))]
        out = self._open(todo) if todo else []
        if not out:
            for g in GUESSES:
                out = self._open([(origin + g, None)])
                if out:
                    break
        return out

    def _open(self, todo):
        out, seen = {}, set()
        while todo and len(seen) < MAX_MAPS and len(out) < MAX_ADDRESSES:
            # files whose name speaks of the subject first, dull ones last, then the most recently changed
            todo.sort(key=lambda x: (not self.wanted(x[0]), bool(DULL_MAP.search(urlsplit(x[0]).path)), -(x[1].timestamp() if x[1] else 0)))
            url, _ = todo.pop(0)
            if url in seen:
                continue
            seen.add(url)
            body = self._get(url)
            head = body[:600].lstrip().lower()
            if b"<html" in head or b"<!doctype html" in head:
                continue
            if b"<" not in head:                              # a plain text sitemap: one address per line
                got = [(ln.strip(), None) for ln in body.decode("utf-8", "replace").splitlines() if ln.strip().startswith("http")]
                out.update(dict(got[:MAX_ADDRESSES]))
                continue
            index, got = parse_sitemap(body)
            if got:
                self.read.append(url)
            if index:
                todo += [x for x in got if x[0] not in seen]
            else:
                for u, t in got[:MAX_ADDRESSES - len(out)]:
                    out[u] = t
        return list(out.items())


def parse_sitemap(body):
    """(is it an index, [(address, last changed)])"""
    try:
        root = etree.fromstring(body, etree.XMLParser(resolve_entities=False, load_dtd=False, no_network=True, recover=True))
    except (etree.XMLSyntaxError, ValueError):
        return False, []
    if root is None:
        return False, []
    out = []
    for el in root:
        if not isinstance(el.tag, str):
            continue
        said = {etree.QName(c).localname: (c.text or "").strip() for c in el if isinstance(c.tag, str)}
        if said.get("loc", "").startswith("http"):
            out.append((said["loc"], when(said.get("lastmod"))))
    return etree.QName(root).localname == "sitemapindex", out


def key_in_address(samples):
    """Where a record's page address carries the key its data call asks for: a pattern with one group, or None.
    `samples` are (page address, key) pairs; all must agree, and there must be two."""
    for rx in (r"(?:^|[/_=-])(\d{3,})/?$", r"/([^/]+)/?$", r"/([^/]+)/[^/]+/?$"):
        got = [re.search(rx, unquote(urlsplit(u).path)) for u, _ in samples]
        if len(samples) >= 2 and all(m and m[1] == str(k) for m, (_, k) in zip(got, samples)):
            return re.compile(rx)
    return None


class Walk:
    """One site, one run."""
    def __init__(self, explorer, home, seeds, pages, run_id, now):
        self.x, self.p, self.home, self.seeds, self.pages, self.run_id, self.now = explorer, explorer.p, home, seeds, pages, run_id, now
        self.eyes = Harvest(explorer.p, explorer.f, now)
        hosts = {re.sub(r"^www\.", "", urls.host(u)) for u in seeds}
        self.hosts = {h for h in hosts if not any(h != o and h.endswith("." + o) for o in hosts)}
        self.under = [urlsplit(u).path.rstrip("/") for u in seeds] if home in explorer.shared else None      # a guest on somebody's platform
        self.lines, self.n_read = Counter(), 0             # how many pages carry a line: what most carry is the site's own
        self.tried, self.hits = Counter(), Counter()
        self.useful = Counter()                 # pages of a shape that gave a record or led to records (a list)
        self.buckets, self.keys = defaultdict(list), set()
        self.good_shapes, self.known = set(), {}
        self.fresh = []
        self.calls, self.by_call = [], set()      # data calls that give a record by the key in its address; shapes read that way
        self.stats = Counter()
        self.promised = set()                     # addresses a list's markup named as live records
        t = explorer.p.discovery["include"]
        self.many = [re.compile(r"\b" + re.escape(w) + r"s\b", re.I) for w in t if "*" not in w]      # a name in the plural is a list's name

    # ---- the queue --------------------------------------------------------------------------------------
    def mine(self, url):
        h = re.sub(r"^www\.", "", urls.host(url))
        if not any(h == x or h.endswith("." + x) for x in self.hosts):
            return False
        return not self.under or any(urlsplit(url).path.startswith(u) for u in self.under)

    def worth(self, url, text="", lastmod=None, depth=0):
        """How promising an address looks before anything is read; below 0 it is not worth a request."""
        p = urlsplit(url)
        path = unquote(p.path)
        if SKIP_EXT.search(path) or JUNK.search(path) or len(url) > 400:
            return -9
        q = parse_qsl(p.query)
        if len(q) > 2 or (q and not PAGE_PARAM.search(p.query) and len(q) > 1):
            return -9                                        # filters and sort orders: the same records over and over
        words = re.sub(r"[-_/.+]", " ", f"{text} {path}")
        s = 1.0 + 3.0 * _any(self.eyes.ex.include, words)
        s += 1.5 * (s < 4 and _any(self.eyes.hints, words)) - 1.5 * _any(self.eyes.doubts, words)
        s += 1.0 * bool(LISTY.search(path) and path.count("/") <= 3) - 2.0 * bool(LANGS.match(path)) - 0.3 * depth
        years = [int(y) for y in YEAR.findall(words)]
        if years:
            s += 1.0 if max(years) >= self.now.year else -4.0
        if lastmod:
            age = (self.now - lastmod).days
            s += 1.0 if age <= 60 else -3.0 if age > 400 else 0.0
        return s

    def add(self, url, how, via="", text="", lastmod=None, depth=0, rank=None):
        key = urls.url_key(url)
        if key in self.keys:
            return False
        rank = self.worth(url, text, lastmod, depth) if rank is None else rank
        if rank < 0:
            return False
        self.keys.add(key)
        item = (rank, url.split("#")[0], key, how, depth)
        self.fresh.append((self.p.name, key, self.home, item[1], how, via, lastmod, depth, rank, self.now))
        self.buckets["outside" if how == "outside" else shape(url)].append(item)
        return True

    def next(self):
        """The best address left, judged by its own words and by what others of its shape turned out to hold."""
        best = None
        for s, items in self.buckets.items():
            if not items:
                continue
            t, h = self.tried[s], self.hits[s]
            if s != "outside" and t >= DEAD_SHAPE and not self.useful[s]:
                continue
            bonus = 4.0 * h / t if t and h else -5.0 if t >= PATIENCE else 2.0 * (s in self.good_shapes)
            if s == "outside" and t >= 40 + 4 * h:
                continue
            if not best or items[-1][0] + bonus > best[0]:
                best = (items[-1][0] + bonus, s)
        return (best[1], self.buckets[best[1]].pop()) if best else None

    def arrange(self):
        """Best last (they are popped). Among equals, both ends of a sitemap first: the newest stand at one of them."""
        for s, items in self.buckets.items():
            n = len(items)
            order = sorted(enumerate(items), key=lambda x: (x[1][0], -min(x[0], n - 1 - x[0])))
            self.buckets[s] = [it for _, it in order]

    def load(self, conn):
        for r in conn.execute("SELECT url_key, url, how, depth, rank, due_at, status, read_at FROM site_pages WHERE profile=%s AND site=%s", (self.p.name, self.home)):
            self.keys.add(r["url_key"])
            if r["read_at"] is not None and r["how"] != "outside":         # what earlier runs learned about each shape
                self.tried[shape(r["url"])] += 1
                self.hits[shape(r["url"])] += r["status"] == "record"
                self.useful[shape(r["url"])] += r["status"] in ("record", "list")
            if r["due_at"] is None or r["due_at"] <= self.now:
                self.buckets["outside" if r["how"] == "outside" else shape(r["url"])].append((r["rank"], r["url"], r["url_key"], r["how"], r["depth"]))
        for r in conn.execute("SELECT canonical->>'url' AS url, published FROM entities WHERE profile=%s AND status='active' AND canonical->>'url' LIKE 'http%%'", (self.p.name,)):
            self.known[urls.url_key(r["url"])] = r["published"]
            if site(r["url"]) == self.home:
                self.good_shapes.add(shape(r["url"]))

    def learn_calls(self, conn):
        """A site whose pages are empty until a script runs was learned with the call that fills them. Find the call's key
        in the page addresses, and every address a sitemap gives can be read the same way, without a browser."""
        for r in conn.execute("SELECT plan FROM site_plans WHERE profile=%s AND plan IS NOT NULL AND url = ANY(%s)", (self.p.name, self.seeds)).fetchall():
            for plan in r["plan"]["plans"]:
                d = plan.get("detail") or {}
                if d.get("access") != "api" or plan["access"] not in ("api", "embedded", "html"):
                    continue
                cols = set(re.findall(r"\{([\w.\[\]]+(?:\|last)?)\}", d["request"]["url"] + (d["request"].get("body") or "")))
                if len(cols) != 1:
                    continue
                col, last = (cols.pop().split("|") + [""])[:2]
                samples = []
                for row in self.eyes.open(plan, plan["request"])[0][:20]:
                    f = R.read_row(row, plan["columns"], self.eyes.sem, self.eyes.ctx(plan["base"]))[0]
                    if f.get("url") and row.get(col) not in (None, "") and self.mine(f["url"]):
                        samples.append((f["url"], str(row[col]).rsplit("/", 1)[-1] if last else str(row[col])))
                rx = key_in_address(samples)
                if rx and not any(c[0]["request"] == d["request"] for c in self.calls):
                    self.calls.append((d, col, rx, {shape(u) for u, _ in samples}, plan["columns"]))

    def called(self, url):
        """(record, its name) from the site's own data call for this address, or None."""
        for d, col, rx, shapes, listed in self.calls:
            m = rx.search(unquote(urlsplit(url).path))
            if not m or (shape(url) not in shapes and not m[1].isdigit()):
                continue
            o = detail_object(self.x.f, d, {col: m[1]})
            if o is None:
                continue
            row, ctx = R.flatten(o), self.eyes.ctx(url)
            # one service, one vocabulary: where the list's own columns exist here too they were proven on many records
            got, raws = {}, {}
            for cols in ({k: v for k, v in listed.items() if v["col"] in row and k != "url"}, {k: v for k, v in d["columns"].items() if v["score"] >= 0.7},
                         {k: v for k, v in R.match_columns([row], self.eyes.sem, ctx).items() if v["score"] >= 0.8 or k == self.eyes.name}):
                more, said = R.read_row(row, cols, self.eyes.sem, ctx)
                for k, v in more.items():
                    if isinstance(v, list):                   # 'new_item', 'new_item': a code of the site's own, not a label
                        v = [x for x in v if not re.fullmatch(r"[a-z]+(?:_[a-z]+)+", str(x))]
                    if k not in got and v not in (None, "", []):
                        got[k], raws[k] = v, said.get(k)
            name = N.label(got.get(self.eyes.name))
            slug = re.sub(r"[\W_]+", "", unquote(urlsplit(url).path).lower())
            words = [w for w in re.findall(r"\w{3,}", name.lower())]
            if words and sum(w in slug for w in words) >= 0.5 * len(words):      # the answer is about this address, not another thing with its number
                got.pop("url", None)
                return got, raws, name, row
        return None

    def flush(self, conn):
        if self.fresh:
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO site_pages(profile, url_key, site, url, how, via, lastmod, depth, rank, found_at) "
                                "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING", self.fresh)
            self.fresh = []

    def maps(self, conn):
        wanted = lambda name: _any(self.eyes.ex.include + self.eyes.hints, re.sub(r"[-_/.]", " ", urlsplit(name).path)) or "event" in name      # noqa: E731
        origins = dict.fromkeys("{0.scheme}://{0.netloc}".format(urlsplit(u)) for u in self.seeds)
        if self.under:
            return
        for origin in list(origins)[:4]:
            sm = Sitemaps(self.x.f, wanted)
            found = [(u, t) for u, t in sm.all(origin) if self.mine(u)]
            self.stats["sitemaps"] += len(sm.read)
            self.stats["in_sitemaps"] += len(found)
            changed = {urls.url_key(u): t for u, t in found if t}
            ranked = sorted(((self.worth(u, "", t), i, u, t) for i, (u, t) in enumerate(found)), key=lambda x: -x[0])
            floor = 2.0 if len(ranked) > KEEP else 0.0
            for w, _, u, t in sorted(ranked[:KEEP], key=lambda x: x[1]):
                if w >= floor:
                    self.add(u, "sitemap", origin, lastmod=t, rank=w)
            # a page that changed since it was read is due again
            back = [(u, t) for u, t in changed.items() if u in self.keys and (self.now - t).days <= 30][:2000]
            if back:
                with conn.cursor() as cur:
                    cur.executemany("UPDATE site_pages SET due_at=NULL, lastmod=%s WHERE profile=%s AND url_key=%s AND read_at < %s",
                                    [(t, self.p.name, k, t) for k, t in back])

    # ---- the walk ----------------------------------------------------------------------------------------
    def run(self):
        with self.x.store.connect() as conn:
            conn.autocommit = True
            self.load(conn)
            self.maps(conn)
            try:
                self.learn_calls(conn)
            except Exception as exc:  # noqa: BLE001 - the pages can still be read one by one
                self.x.out(f"    ! {self.home}: data calls not usable: {str(exc)[:80]}")
            for u in self.seeds:                             # always: this is where new addresses appear
                self.keys.discard(urls.url_key(u))
                self.add(u, "seed", rank=50)
                root = "{0.scheme}://{0.netloc}/".format(urlsplit(u))
                if not self.under:
                    self.add(root, "seed", rank=40)
            self.arrange()
            self.flush(conn)
            refused, recent, spent = 0, [], 0
            while spent < self.pages * 3:
                if spent >= DRY and not any(recent) and not self.stats["already_listed"]:
                    self._rest(conn)                                          # nothing here for us now
                    break
                if spent >= self.pages and sum(recent[-30:]) < 3:         # over budget, unless it still pays
                    break
                got = self.next()
                if not got:
                    self.stats["finished"] = 1
                    if spent and not any(recent) and not self.stats["already_listed"]:
                        self._rest(conn)                                      # all it had to offer gave nothing
                    break
                s, (rank, url, key, how, depth) = got
                if self.known.get(key) and how != "seed":                  # listed already, and kept fresh by the harvest
                    self._mark(conn, key, "record", "already listed")
                    self.stats["already_listed"] += 1
                    self.hits[s] += 1
                    self.useful[s] += 1
                    self.tried[s] += 1
                    continue
                spent += 1
                self.x.f.limiter.wait("site:" + self.home if how != "outside" else "away:" + urls.host(url))
                self.stats["pages"] += 1
                self.tried[s] += 1
                if s in self.by_call:
                    kind, hit = self.save(conn, self.from_call(url), url, key)
                    self.hits[s] += hit
                    self.useful[s] += hit
                    recent.append(hit)
                    self._mark(conn, key, kind)
                    continue
                r = self.x.f.fetch(url)
                if r.blocked:
                    self._mark(conn, key, "gone", r.blocked)
                    self.stats["refused"] += 1
                    refused += how != "outside"
                    if refused >= REFUSALS:
                        self.stats["stopped"] = 1
                        break
                    continue
                if not r.ok or not r.body or not re.match(rb"\s*(?:<|\xef\xbb\xbf)", r.body[:20]):
                    self._mark(conn, key, "gone", r.error or r.content_type[:60])
                    continue
                refused = 0 if how != "outside" else refused
                kind, hit = self.page(conn, r.body, r.final_url or url, key, how, depth)
                self.hits[s] += hit
                self.useful[s] += hit or kind == "list"
                recent.append(hit)
                if self.fresh:
                    for b in {shape(f[3]) if f[4] != "outside" else "outside" for f in self.fresh}:
                        self.buckets[b].sort(key=lambda it: it[0])
                    self.flush(conn)
                self._mark(conn, key, kind)
            self.stats["left"] = sum(map(len, self.buckets.values()))
        return self.stats

    def _rest(self, conn):
        """Leave the site alone for REST days: it gave nothing in this walk."""
        self.stats["dry"] = 1
        conn.execute("UPDATE site_plans SET crawl_rest=%s WHERE profile=%s AND url IN (SELECT unnest(%s::text[]))",
                     (self.now + timedelta(days=REST), self.p.name, list(self.seeds)))

    def _mark(self, conn, key, kind, note=None):
        conn.execute("UPDATE site_pages SET status=%s, note=%s, read_at=%s, due_at=%s WHERE profile=%s AND url_key=%s",
                     (kind, note, self.now, self.now + timedelta(days=AGAIN[kind]), self.p.name, key))

    def page(self, conn, body, url, key, how, depth):
        """Read one page: its links go to the queue, its record (if it is one) to the directory. (kind, 1 if it gave a record)"""
        text = body.decode("utf-8", "replace")
        root = signup.parse(text)
        if root is None:
            return "page", 0
        inside = how != "outside" and self.mine(url)
        lines = visible_text(root).split("\n")
        thin = len(" ".join(lines)) < 300
        if inside and thin and self.calls:
            got = self.from_call(url)
            if got != "no_call":
                self.by_call.add(shape(url))                  # the page itself holds nothing: ask the call straight away next time
                return self.save(conn, got, url, key)
        if thin and self.x.renders > 0 and (inside and len(root.xpath("//a[@href]")) < 8):
            drawn = self.x.draw(url)                          # drawn by script: nothing to read without opening it
            if drawn:
                text, body = drawn, drawn.encode()
                root = signup.parse(text)
                lines = visible_text(root).split("\n")
                self.stats["drawn"] += 1
        new = self.named(body, url, depth) + self.links(root, url, depth) if inside and depth < 8 else 0
        self.n_read += 1
        self.lines.update(set(lines))
        kind, hit = self.save(conn, self.record(body, text, root, lines, url), url, key)
        return ("list" if kind == "page" and new >= 5 else kind), hit

    def save(self, conn, got, url, key):
        """Put a record in the directory, or count why the page holds none. (kind of page, 1 if it gave a record)"""
        if isinstance(got, str):
            self.stats[got] += 1
            return ("past" if got == "past" else "page"), 0
        fields, raws, why = got
        stats = Counter()
        try:
            c = self.eyes.candidate(fields, raws, self.home, key, prefix="page")
            c.source_id = f"page:{urls.url_key(fields['url'])}"
            for e in self.p.schema.validate(c.fields):        # a value of the wrong shape is dropped, not the record
                k = re.split(r"[:.]", e)[0]
                c.fields.pop(k, None), c.evidence.pop(k, None)
            c.evidence[admit.CATEGORY] = {"raw": why, "method": "learned"}
            with self.x.store.tx() as tx:
                ingest(tx, self.p, c, url=fields["url"], origin=url, doc_key=None, priority=3, lead_url=url,
                       content_hash=hashlib.sha256(N.jdump(c.fields).encode()).hexdigest(), run_id=self.run_id, now=self.now, stats=stats)
        except Exception as exc:  # noqa: BLE001 - one odd record must not stop the site
            self.stats["ingest_errors"] += 1
            self.x.out(f"    ! {url[:80]}: {str(exc)[:100]}")
            return "page", 0
        self.stats["records"] += 1
        self.stats["new_entities"] += stats["new_entities"]
        return "record", 1

    def named(self, body, base, depth):
        """The records a list page names in its markup: live ones on our subject, so their pages come first."""
        if b"schema.org" not in body:
            return 0
        n = 0
        got = self.eyes.ex.from_document(Doc(url=base, final_url=base, content_type="text/html", body=body), {"include": []})
        for c in got if len(got) > 1 else []:
            u = urls.absolute(base, N.label(c.fields.get("url")))
            if not u or not self.mine(u) or urls.url_key(u) == urls.url_key(base) or not c.fields.get("startDate") or not self.eyes.live(c.fields):
                continue
            key = urls.url_key(u)
            if key in self.promised or key in self.known:
                continue
            self.promised.add(key)
            waiting = next(((b, it) for b in (self.buckets[shape(u)],) for it in b if it[2] == key), None)
            if waiting:                                       # a sitemap gave it already: it moves to the front
                waiting[0].remove(waiting[1])
            elif key in self.keys:
                continue                                      # read already
            self.keys.discard(key)
            n += self.add(u, "link", base, depth=depth + 1, rank=NAMED)
        return n

    def links(self, root, base, depth):
        n = 0
        for a in root.xpath("//a[@href] | //link[@rel='next'][@href]"):
            u = urls.absolute(base, a.get("href"))
            if not u:
                continue
            text = " ".join((a.text_content() or "").split())[:120]
            if self.mine(u):
                n += self.add(u, "link", base, text, depth=depth + 1)
            elif not self.x.foreign(u) and not a.xpath("boolean(ancestor::footer | ancestor::nav | ancestor::header)"):
                words = re.sub(r"[-_/.]", " ", f"{text} {urls.host(u)} {unquote(urlsplit(u).path)}")
                if _any(self.eyes.ex.include + self.eyes.hints, words) and not JUNK.search(urlsplit(u).path) and not SKIP_EXT.search(urlsplit(u).path):
                    self.add(u, "outside", base, text, depth=depth + 1, rank=3.0)
        return n

    # ---- is this page one record? -----------------------------------------------------------------------
    def record(self, body, text, root, lines, url):
        """(fields, raws, how its category shows) when the page is about exactly one live record; else the reason it is not."""
        eyes = self.eyes
        site_says = {ln for ln in set(lines) if self.lines[ln] >= 3 and self.lines[ln] > 0.2 * self.n_read} if self.n_read > 3 else set()
        own = [ln for ln in lines if ln not in site_says]
        heads = [h for h in _headings(text) if h not in site_says]
        if not _any(eyes.ex.include + eyes.hints, " ".join(heads)) and not any(_any(eyes.ex.include, ln) for ln in own):
            return "off_subject"
        if not DATEISH.search(text):
            return "undated"
        got, raws = page_facts(eyes, body, url)
        name = N.label(got.get(eyes.name)) or N.clean(heading(root))
        if not name:
            return "unnamed"
        if any(rx.search(name) for rx in self.many):
            return "is_a_list"
        self._state(text, name, got, raws, url)
        starts = [a.lower() for p in ("startDate", signup.CLOSES) for a in (self.p.rules.get(p) or {}).get("aliases") or []]
        if max(Counter(ln.partition(":")[0].lower().strip(" ?*-") for ln in own if len(ln) < 90 and ln.partition(":")[0].lower().strip(" ?*-") in starts).values(), default=0) >= 3:
            return "is_a_list"                                # the same label again and again: one after another is described
        got[eyes.name] = name
        if got.get("startDate") and signup.CLOSES in self.p.schema.props and not got.get(signup.CLOSES):
            day, said = signup.closes(root, text, lambda t: eyes.sem.value(signup.CLOSES, signup.CLOSES, t, eyes.ctx(url)))
            last = got.get(self.p.expiration.get("field") or "") or got["startDate"]
            if day and str(day)[:10] <= str(last)[:10]:
                got[signup.CLOSES], raws[signup.CLOSES] = day, said
        said = [m[0] for ln in own for rx in eyes.ex.include for m in rx.finditer(ln)]
        head = " ".join(heads)[:600]
        return self.checked(got, raws, url, {}, f"{head} {said[0]}" if len(said) >= 2 else head)

    def from_call(self, url):
        """The same, read from the site's own data call for this address."""
        got = self.called(url)
        if got is None:
            return "no_call"
        fields, raws, name, row = got
        if any(rx.search(name) for rx in self.many):
            return "is_a_list"
        fields[self.eyes.name] = name
        return self.checked(fields, raws, url, row, "")

    def checked(self, got, raws, url, row, head):
        eyes = self.eyes
        if not got.get("startDate"):
            return "undated"
        if got.get("endDate") and str(got["startDate"])[:10] > str(got["endDate"])[:10]:
            return "undated"
        # the event itself must be ahead; a closing date alone does not make an old page current
        if not eyes.live({k: v for k, v in got.items() if k in ("startDate", self.p.expiration.get("field"))}):
            return "past"
        at = urls.absolute(url, N.label(got.get("url")) or url) or url
        got["url"] = at if site(at) == site(url) and not (urls.is_generic(at) and not urls.is_generic(url)) else url
        if not eyes.proven(got, row, head):
            return "off_subject"
        raws.setdefault(eyes.name, got[eyes.name]), raws.setdefault("url", got["url"])
        return got, raws, "its own words" if eyes.on_topic(got, row, False) else "its own page"

    def _state(self, text, name, got, raws, url):
        """Fill gaps from the object of this name in the page's embedded state, where a script-built page keeps its facts."""
        for blob in R.embedded_json(text):
            path = find_object(blob, name)
            if path is None:
                continue
            o = blob
            for part in [x for x in path.split(".") if x]:
                o = o.get(part) if isinstance(o, dict) else o[int(part)]
            row = R.flatten(o)
            cols = {k: m for k, m in R.match_columns([row], self.eyes.sem, self.eyes.ctx(url)).items() if m["score"] >= 0.8}
            more, said = R.read_row(row, cols, self.eyes.sem, self.eyes.ctx(url))
            for k, v in more.items():
                if k not in got and k != "url":
                    got[k], raws[k] = v, said.get(k)
            return


class Explorer:
    def __init__(self, profile, store, fetcher, renderer=None, out=print, clock=None, shared=(), renders=120):
        from .run import _now
        self.p, self.store, self.f, self.r, self.out, self.clock = profile, store, fetcher, renderer, out, clock or _now
        self.shared, self.renders, self._browser, self._sites = set(shared), renders, threading.Lock(), set()

    def draw(self, url):
        with self._browser:
            if not self.r or self.renders <= 0:
                return None
            self.renders -= 1
        v = self.r.visit(url, interact=False)
        return None if v.blocked or v.error else v.html

    def foreign(self, url):
        """Not one record's own website: a platform that hosts everything, or a site that is walked by itself."""
        return site(url) in self.shared or site(url) in self._sites or bool(signup.CHAT.search(urls.host(url)))

    def run(self, only=None, pages=150, workers=12):
        now, t0, p = self.clock(), time.monotonic(), self.p
        with self.store.connect() as conn:
            conn.autocommit = True
            register_profile(conn, p)
            rows = conn.execute("SELECT url, status FROM site_plans WHERE profile=%s AND status NOT IN ('blocked','retired','dropped') "
                                "AND (crawl_rest IS NULL OR crawl_rest <= %s) ORDER BY url", (p.name, now)).fetchall()
            self._sites = {site(r["url"]) for r in conn.execute("SELECT url FROM site_plans WHERE profile=%s", (p.name,))}
            by = defaultdict(list)
            for r in rows:
                if not only or any(o in r["url"] for o in only):
                    by[site(r["url"])].append(r["url"])
            run_id = conn.execute("INSERT INTO runs(profile, kind, started_at, status) VALUES (%s,'crawl',%s,'running') RETURNING id", (p.name, now)).fetchone()["id"]
            total = Counter()

            def one(item):
                home, seeds = item
                t = time.monotonic()
                try:
                    st = Walk(self, home, seeds, pages, run_id, now).run()
                except Exception as exc:  # noqa: BLE001 - one odd site must not stop the rest
                    self.out(f"  {home[:34]:34} ! {type(exc).__name__}: {str(exc)[:120]}")
                    return Counter({"failed_sites": 1})
                self.out(f"  {home[:34]:34} sitemap={st['in_sitemaps']:6} read={st['pages']:4} records={st['records']:4} new={st['new_entities']:4} "
                         f"past={st['past']:4} known={st['already_listed']:4} left={st['left']:5} {time.monotonic() - t:5.0f}s"
                         + ("  ! refused us, stopped" if st["stopped"] else "") + (f"  dry: rests {REST} days" if st["dry"] else ""))
                return st
            with ThreadPoolExecutor(workers) as pool:
                for st in pool.map(one, sorted(by.items(), key=lambda kv: -len(kv[1]))):
                    total.update(st)
            with self.store.connect() as tx:
                total["joined"] += sweep(tx, p, now)
                expire(tx, p, run_id, now, total)
            total["sites"], total["seconds"] = len(by), round(time.monotonic() - t0)
            conn.execute("UPDATE runs SET finished_at=%s, status='done', stats=%s WHERE id=%s", (self.clock(), J(dict(total)), run_id))
        return run_id, total
