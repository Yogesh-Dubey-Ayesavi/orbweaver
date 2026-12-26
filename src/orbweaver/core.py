"""The Python interface: one recipe, and what can be done with it."""
import re
from collections import Counter
from datetime import date, datetime, timezone
from pathlib import Path

import yaml

from brabble.engine import admit, export, kinds, urls
from brabble.engine import proxy as proxies
from brabble.engine.crawler import Crawler
from brabble.engine.ingest import rebuild_entity
from brabble.engine.learn import Harvest, Learner
from brabble.engine.records import Semantics
from brabble.engine.sites import Sites
from brabble.engine.store import J, Store, where

from . import recipe as recipes
from . import trace
from .lessons import same

HOW = """# Correct what is wrong in these records, then run: orbweaver learn <the recipe of {recipe}>
#
#   a wrong value              write the right one
#   a value that is not there  write null
#   not what you asked for     set wanted: false
#
# What you leave as it is counts as right. Delete a record, or a line of it, that you did not check.
"""



def _quiet(_):
    pass


class Orbweaver:
    """`recipe` is a file, YAML text or a mapping. `database` is the path of a SQLite file, made when it is not there, or
    postgresql://...; without one, DISCOVER_DATABASE_URL, else orbweaver.db beside the recipe.
    `preview` needs no database. `web` replaces the network, for tests.
    `proxy` is where requests go out: 'http://name:password@host:8080', 'socks5://host:1080', or False for straight. Without
    one, the recipe's `proxy:` holds, then ORBWEAVER_PROXY. Set `orb.proxy` at any time: the next call follows it."""
    def __init__(self, recipe, database=None, *, browser=True, browsers=1, out=None, web=None, folder=None, proxy=None, no_proxy=None):
        self._recipe, self._folder = recipe, folder
        self.profile = recipes.build(recipe, folder)
        if proxy is not None:
            self.proxy = proxy
        if no_proxy is not None:
            self.no_proxy = no_proxy
        self.name = self.profile.name
        self.fields = [k for k in self.profile.schema.props if k != "url"]
        self._database = where(database, self.profile.path.parent)
        self._browser, self._browsers, self._out, self._given, self._db = browser, browsers, out or _quiet, web, None

    @property
    def proxy(self):
        return self.profile.proxy

    @proxy.setter
    def proxy(self, value):
        proxies.sound(value)
        self.profile.proxy = value

    @property
    def no_proxy(self):
        return self.profile.no_proxy

    @no_proxy.setter
    def no_proxy(self, value):
        proxies.hosts(value)
        self.profile.no_proxy = value

    # ---- reading the web ----------------------------------------------------------------------
    def _web(self):
        return _Borrowed(self._given) if self._given else Crawler.for_profile(self.profile, self._browser, self._browsers)

    def preview(self, source=None, limit=5):
        """What one source gives with this recipe, read now and not saved: the quick way to tune a recipe."""
        url = source or self.profile.sources[0]["url"]
        with self._web() as web:
            got = Learner(self.profile, web, getattr(web, "renderer", None)).learn(url)
            out = {"source": url, "status": got["status"], "reason": got.get("reason"), "steps": got["steps"], "found": 0, "records": [], "filled": {}}
            if got["status"] != "learned":
                return out
            h, sorts = Harvest(self.profile, web), kinds.of(self.profile)
            for plan in got["plans"]:
                recs, _ = h.listing(plan, 1, getattr(web, "renderer", None))
                out["found"] += len(recs)
                for f, _, row in recs[:max(0, limit - len(out["records"]))]:
                    extra = h.detail(plan, f, row)[0] if any(k not in f for k in self.fields) else {}
                    rec = {k: v for k, v in {**extra, **f}.items() if k in self.profile.schema.props}
                    if self.profile.settle:
                        self.profile.settle(rec)
                    why = admit.judge(self.profile, rec, [])
                    out["records"].append({**rec, **({"held_back": why} if why else {})})
            n = max(1, len(out["records"]))
            out["filled"] = {k: round(sum(k in r for r in out["records"]) / n, 2) for k in self.fields}
            out["sorted_by_meaning"] = bool(sorts)
            return out

    def run(self, new=None, relearn=False, pages=120):
        """Learn the sources not known yet, then collect. `new` stops after about that many new records. Returns the counts."""
        store = self._store()
        with self._web() as web:
            s = Sites(store, web, out=self._out, renderer=getattr(web, "renderer", None))
            learned = s.learn(self.profile, [x["url"] for x in self.profile.sources], relearn, rest=None if relearn else "1d")
            with store.connect() as conn:
                again = conn.execute("SELECT reread FROM snapshots WHERE profile=%s", (self.name,)).fetchone()
            got = s.harvest(self.profile, max_pages=pages, workers=8, aim=new, reread=bool(again and again["reread"]))
            with store.connect() as conn:
                conn.execute("UPDATE snapshots SET reread=%s WHERE profile=%s", (False, self.name))
        return {"sources": dict(learned), "new": got["new_entities"], "listed": got["listed"], "held_back": got["held"], "seconds": got["seconds"],
                "problems": self.problems()}

    # ---- what was collected ---------------------------------------------------------------------
    def _store(self):
        if self._db is None:
            self._db = Store(self._database)
            self._db.init()
        return self._db

    def records(self, limit=None, offset=0, include_expired=False):
        """The records that passed, newest first: your fields, and `url`, `id`, `updated_at` and `sources`."""
        with self._store().connect() as conn:
            rows = export.load_entities(conn, self.profile, include_expired=include_expired)
        rows = sorted(rows, key=lambda r: -r["id"])[offset:None if limit is None else offset + limit]
        return [{"id": r["id"], **{k: r["fields"].get(k) for k in [*self.fields, "url"]}, "status": r["status"],
                 "updated_at": r["updated_at"].isoformat(), "sources": sorted({s["url"] for s in r["sources"] if s["url"]})} for r in rows]

    def csv(self):
        with self._store().connect() as conn:
            return export.to_csv(self.profile, export.load_entities(conn, self.profile))

    def held(self):
        """[{"why", "count", "examples"}]: what was read and kept off the list."""
        with self._store().connect() as conn:
            return [{"why": why, "count": n, "examples": names} for why, n, names in admit.report(conn, self.profile)]

    def problems(self):
        """Sources that gave nothing, and why."""
        with self._store().connect() as conn:
            mine = {urls.url_key(s["url"]) for s in self.profile.sources}
            return [{"source": r["url"], "status": r["status"], "reason": r["reason"]} for r in conn.execute(
                "SELECT url_key, url, status, reason FROM site_plans WHERE profile=%s AND status<>'learned' ORDER BY url", (self.name,)) if r["url_key"] in mine]

    # ---- learning from corrections --------------------------------------------------------------
    def snapshot(self, path=None, limit=50):
        """Write up to `limit` records to a YAML file, to be corrected by hand and given to `learn`. Returns its path."""
        path = Path(path) if path else self._beside("snapshot.yaml")
        with self._store().connect() as conn:
            before = conn.execute("SELECT records FROM snapshots WHERE profile=%s", (self.name,)).fetchone()
            if path.is_file() and before and self._changed(self._corrected(path), before["records"]):
                raise recipes.RecipeError([f"{path} has corrections that were not learned yet: run learn first, or delete the file"])
            rows = conn.execute("SELECT id, canonical, published, held FROM entities WHERE profile=%s AND status='active' AND canonical->>'url' LIKE 'http%%' ORDER BY id DESC",
                                (self.name,)).fetchall()
        out = [r for r in rows if r["published"]]
        doubt = [r for r in rows if r["held"] == [kinds.NOT]][:limit // 5]         # turned away for what they are: that may be wrong too
        out = out[:max(0, limit - len(doubt))] + doubt
        if not out:
            raise recipes.RecipeError(["there are no records to correct yet: run the recipe first"])
        recs = [{"url": r["canonical"]["url"], "wanted": bool(r["published"]), **{k: r["canonical"].get(k) for k in self.fields}} for r in out]
        path.write_text(HOW.format(recipe=self.name) + yaml.safe_dump(recs, sort_keys=False, allow_unicode=True, width=1000), encoding="utf-8")
        self._keep({r["url"]: r for r in recs})
        return path

    def learn(self, path=None):
        """Learn from a corrected snapshot, or from examples written by hand in the same form. Returns what was learned for each
        property: {"checked", "corrected", "right_before", "right_after", "note"}. `right_after` is measured on records
        left out while learning."""
        path, store = Path(path) if path else self._beside("snapshot.yaml"), self._store()
        given = self._corrected(path)
        with store.connect() as conn:
            row = conn.execute("SELECT records FROM snapshots WHERE profile=%s", (self.name,)).fetchone()
        before, lessons, props = dict(row["records"]) if row else {}, self.profile.lessons, self.profile.schema.props
        changed = self._changed(given, before)
        new = [r["url"] for r in given if r["url"] not in before]
        looked_up = [k for k in self.fields if not props[k].enum and (changed[k] or new)]
        seen = trace.read(self, [r for r in given if r.get("wanted", True)],
                          {r["url"] for r in given if any(r.get(k) is not None and not same(r[k], (before.get(r["url"]) or {}).get(k)) for k in looked_up)}) if looked_up else None
        for u in new if seen else ():
            if u in seen.now:
                before[u] = {**{k: None for k in self.fields}, **seen.now[u], "url": u, "wanted": True}
        changed = lessons.take(given, before)
        report = {k: {"checked": sum(k in r["right"] for r in lessons.records.values()), "corrected": changed[k]} for k in self.fields}
        for k, got in {**(seen.learn(lessons, looked_up) if seen else {}), **lessons.learn_choices(self.profile)}.items():
            report[k].update(got)
        lessons.save()
        way = self.profile.proxy, self.profile.no_proxy
        self.profile = recipes.build(self._recipe, self._folder)
        self.profile.proxy, self.profile.no_proxy = way
        self._keep({**before, **{r["url"]: {"wanted": True, **r} for r in given}}, reread=bool(seen and seen.moved))
        taken, let_in = self._settle_all()
        out = {"records": len(given), "corrected": sum(1 for r in given if self._changed([r], row["records"] if row else {})), "properties": {k: v for k, v in report.items() if v["corrected"] or "note" in v}}
        if changed["wanted"]:
            out["wanted"] = {"corrected": changed["wanted"], "taken_off": taken, "let_in": let_in}
        lost = [u for u in new if not (seen and u in seen.now)]
        if lost:
            out["not_on_the_sources"] = lost
        if seen and seen.moved:
            out["next"] = "the next run reads every record again from the new places"
        return out

    def _beside(self, ending):
        return self.profile.path.parent / f"{self.name}.{ending}"

    def _keep(self, records, reread=False):
        with self._store().connect() as conn:
            conn.execute("INSERT INTO snapshots(profile, taken_at, records, reread) VALUES (%s,%s,%s,%s) ON CONFLICT (profile) DO UPDATE SET "
                         "taken_at=EXCLUDED.taken_at, records=EXCLUDED.records, reread=(EXCLUDED.reread OR snapshots.reread)",
                         (self.name, datetime.now(timezone.utc), J(records), reread))

    def _changed(self, given, before):
        n = Counter()
        for r in given:
            old = before.get(r["url"])
            if old is not None:
                n["wanted"] += r.get("wanted", True) != old.get("wanted", True)
                n.update(k for k in self.fields if k in r and not same(r[k], old.get(k)))
        return +n

    def _corrected(self, path):
        """The records of a snapshot file, each value in the form it is stored in. RecipeError names every mistake."""
        if not path.is_file():
            raise recipes.RecipeError([f"no such file: {path}; make one with snapshot"])
        try:
            rows = yaml.safe_load(path.read_text(encoding="utf-8"))
        except yaml.YAMLError as e:
            raise recipes.RecipeError([f"{path.name}: not valid YAML: " + " ".join(str(e).split())[:300]]) from e
        if not isinstance(rows, list) or not rows or not all(isinstance(r, dict) for r in rows):
            raise recipes.RecipeError([f"{path.name}: a list of records, each starting with '- url:'"])
        sem, bad, out = Semantics(self.profile), [], []
        for i, r in enumerate(rows, 1):
            at = f"record {i} ({str(r.get('url'))[:60]})"
            if not re.match(r"https?://", str(r.get("url") or "")):
                bad.append(f"{at}: needs its url")
                continue
            bad += [f"{at}: '{k}' is not a property of the schema" for k in r if k not in {*self.fields, "url", "wanted"}]
            if not isinstance(r.get("wanted", True), bool):
                bad.append(f"{at}: wanted is true or false")
            rec = {k: r[k] for k in ("url", "wanted") if k in r}
            for k in [k for k in self.fields if k in r]:
                v = r[k].isoformat() if isinstance(r[k], date) else r[k]
                if v not in (None, "", []):
                    spec = self.profile.schema.props[k]
                    fit = next((e for e in spec.enum if str(e).casefold() == str(v).casefold()), None) if spec.enum else sem.value(k, k, v, None, "told")
                    if fit is None or any(e.startswith((f"{k}:", f"{k}.")) for e in self.profile.schema.validate({k: fit})):
                        bad.append(f"{at}: {k}: {str(v)[:60]!r} is not {'one of ' + ', '.join(map(str, spec.enum)) if spec.enum else 'what the schema asks for'}")
                    v = fit
                rec[k] = v if v not in ("", []) else None
            out.append(rec)
        if bad:
            raise recipes.RecipeError(bad)
        return out

    def _settle_all(self):
        """Every record held, by what is known now. (how many left the list, how many came onto it)"""
        listed = lambda conn: {r["id"] for r in conn.execute("SELECT id FROM entities WHERE profile=%s AND published", (self.name,))}      # noqa: E731
        with self._store().connect() as conn:
            before = listed(conn)
            for e in conn.execute("SELECT id FROM entities WHERE profile=%s AND status IN ('active','expired')", (self.name,)).fetchall():
                rebuild_entity(conn, self.profile, e["id"], None, datetime.now(timezone.utc), Counter())
            now = listed(conn)
        return len(before - now), len(now - before)

    def close(self):
        if self._db:
            self._db.close()
            self._db = None

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


class _Borrowed:
    """A web handed in from outside stays open."""
    def __init__(self, web):
        self._w = web

    def __enter__(self):
        return self._w

    def __exit__(self, *exc):
        pass
