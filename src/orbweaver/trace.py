"""Where on a site the right value of a property stands, found from records a person has corrected.

The sources are read again as in a run. Each column of a list, each field of a record's data and each label on its page is a
place. The place that gives the right value for the corrected records is learned; one that gave wrong ones is not used again.
"""
import re
from collections import Counter

from lxml import html

from brabble.engine import urls
from brabble.engine import records as R
from brabble.engine.extract import visible_text
from brabble.engine.learn import Harvest, detail_object
from brabble.engine.sites import Sites
from brabble.engine.store import J

from .lessons import same

SURE, PAGES, OPENED = .9, 5, 12          # a place must be right this often; pages of a list, and records opened, to look


def pairs_on(body):
    """(label, value) as a page shows them: 'Label: value', a label above its value, a table of two columns, a list of terms."""
    root = html.fromstring(body)
    lines = [ln for ln in visible_text(root).split("\n")[:1500] if ln.strip()]
    out = [(h.strip(), t.strip()) for h, c, t in (ln.partition(":") for ln in lines) if c and t.strip()]
    out += [(a.strip(" :?*"), b.strip()) for a, b in zip(lines, lines[1:])]
    for el in root.xpath("//dt | //tr[count(*)=2]/*[1]")[:200]:
        nxt = el.getnext()
        if nxt is not None:
            out.append((" ".join(el.text_content().split()).strip(" :"), " ".join(nxt.text_content().split())))
    return [(a.lower(), b[:300]) for a, b in out if 1 < len(a) <= 40 and b and re.search(r"[^\W\d_]", a)]


def best_place(right, places):
    """`right`: {address: value}; `places`: {address: {place: value}}. (place, right on, of) or None. A place must be right nearly
    always, and on two records or more unless there is only one to go by."""
    hit, of = Counter(), Counter()
    for url, v in right.items():
        for place, got in places.get(url, {}).items():
            of[place] += 1
            hit[place] += v is not None and same(got, v)
    sound = [p for p in hit if hit[p] >= min(2, len(right)) and hit[p] >= SURE * of[p]]
    if not sound:
        return None
    order = {"list": 0, "data": 1, "label": 2}
    p = max(sound, key=lambda p: (hit[p], -order[p[0]], -len(p[1])))
    return p, hit[p], of[p]


class Seen:
    def __init__(self, orb):
        self.orb, self.sem, self.now, self.raw, self.plans, self.moved = orb, R.Semantics(orb.profile), {}, {}, {}, False

    def _values(self, prop, url):
        """{place: value} of one property for one record."""
        out = {}
        for place, v in self.raw.get(url, {}).items():
            got = self.sem.value(prop, place[1], v, self.ctx, "told")
            if got is not None:
                out[place] = got
        return out

    def learn(self, lessons, props):
        """Find the place of each property that came out wrong, write it down, and change the sites' plans to it."""
        out = {}
        for prop in props:
            seen = {u: r for u, r in lessons.records.items() if r["wanted"] and prop in r["right"]}
            first = sum(prop not in r["was"] for r in seen.values())
            row = out[prop] = {"right_before": first, "right_after": first}
            row["checked"] = len(seen)
            if first == len(seen):
                continue
            right = {u: r["right"][prop] for u, r in seen.items() if u in self.raw}
            places = {u: self._values(prop, u) for u in right}
            best = best_place(right, places)
            used = Counter(p["columns"][prop]["col"] for _, r in self.plans.values() for p in r["plan"]["plans"] if prop in p["columns"])
            keep = lessons.places.setdefault(prop, {"use": [], "not": [], "labels": []})
            wrong = [c for c in used if self._share(right, places, ("list", c)) < .5 and (not best or best[0] != ("list", c))]
            if not best:
                if wrong and len(right) > 1 and sum(v is None for v in right.values()) >= .5 * len(right):
                    keep["not"] = sorted({*keep["not"], *wrong})
                    self._move(prop, None, wrong)
                    row["right_after"], row["note"] = sum(v is None for v in right.values()), "no longer read from where it was wrong"
                else:
                    row["note"] = "only the corrected records are put right: the value was not found in one place on their pages"
                continue
            (kind, name), n, of = best
            told, looked = 0, {u: v for u, v in right.items() if any(p[0] == kind for p in self.raw[u])}
            for u in looked:                     # each judged by what the others teach
                b = best_place({k: v for k, v in looked.items() if k != u}, places)
                told += bool(b) and same(places[u].get(b[0]), right[u])
            keep["labels" if kind == "label" else "use"] = [name] if kind == "label" else sorted({*keep["use"], name})
            keep["not"] = sorted({*keep["not"], *wrong} - {name})
            self._move(prop, (kind, name), wrong)
            row["checked_again"] = len(looked)
            row["right_after"] = told if len(looked) > 1 else n
            row["note"] = f"now read from {name!r} " + {"list": "in the list", "data": "in the record's data", "label": "on the record's page"}[kind]
            if len(looked) < 3:
                row["note"] += "; learned from very few records, check it"
        for k in [k for k, p in lessons.places.items() if not any(p.values())]:
            del lessons.places[k]
        self._save()
        return out

    def _share(self, right, places, place):
        got = [same(places[u][place], v) for u, v in right.items() if place in places[u]]
        return sum(got) / len(got) if got else 0.0

    def _move(self, prop, to, wrong):
        for _, r in self.plans.values():
            for p in r["plan"]["plans"]:
                if to and to[0] == "list" and to[1] in p.get("_has", ()):
                    p["columns"][prop] = {"col": to[1], "score": 1.0, "transform": None}
                elif prop in p["columns"] and p["columns"][prop]["col"] in wrong:
                    del p["columns"][prop]
                d = p.get("detail") or {}
                if to and to[0] == "data" and "columns" in d:
                    d["columns"][prop] = {"col": to[1], "score": 1.0, "transform": None}
        self.moved = True

    def _save(self):
        if self.moved:
            with self.orb._store().connect() as conn:
                for key, r in self.plans.values():
                    for p in r["plan"]["plans"]:
                        p.pop("_has", None)
                    conn.execute("UPDATE site_plans SET plan=%s WHERE profile=%s AND url_key=%s", (J(r["plan"]), self.orb.name, key))


def read(orb, given, first):
    """Read the sources for the records given: what each place says of them, and what the recipe makes of it now. The pages of
    the records in `first`, those with a corrected value, are opened before others."""
    seen, want, store = Seen(orb), {urls.url_key(r["url"]): r["url"] for r in given}, orb._store()
    mine = lambda conn: conn.execute("SELECT url_key, url, plan FROM site_plans WHERE profile=%s AND plan IS NOT NULL ORDER BY url", (orb.name,)).fetchall()      # noqa: E731
    with orb._web() as web:
        renderer = getattr(web, "renderer", None)
        with store.connect() as conn:
            rows = mine(conn)
        if not rows:
            Sites(store, web, out=orb._out, renderer=renderer).learn(orb.profile, [s["url"] for s in orb.profile.sources])
            with store.connect() as conn:
                rows = mine(conn)
        h, found = Harvest(orb.profile, web), []
        seen.ctx = h.ctx(rows[0]["url"]) if rows else None
        for r in rows:
            seen.plans[r["url_key"]] = r["url_key"], r
            for p in r["plan"]["plans"]:
                recs, _ = h.listing(p, PAGES, renderer)
                p["_has"] = {c for _, _, row in recs for c in row}
                for f, _, row in recs:
                    url = want.get(urls.url_key(f.get("url") or ""))
                    if not url or url in seen.raw:
                        continue
                    seen.raw[url], seen.now[url] = {("list", c): v for c, v in row.items()}, {k: v for k, v in f.items() if k in orb.profile.schema.props}
                    found.append((url, p, f, row))
        for url, p, f, row in sorted(found, key=lambda x: x[0] not in first)[:OPENED]:
            at, d = seen.raw[url], p.get("detail") or {}
            seen.now[url] = {k: v for k, v in {**h.detail(p, f, row)[0], **f}.items() if k in orb.profile.schema.props}
            o = detail_object(web, d, row) if d.get("access") == "api" else h.page_object(url, d["path"]) if d.get("access") == "embedded" else None
            at.update({("data", c): v for c, v in R.flatten(o).items()} if o else {})
            page = web.fetch(url)
            if page.ok and page.body:
                for label, v in pairs_on(page.body):
                    at.setdefault(("label", label), v)
    return seen
