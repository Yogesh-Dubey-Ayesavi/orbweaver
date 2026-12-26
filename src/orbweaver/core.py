"""The Python interface: one recipe, and what can be done with it."""
from brabble.engine import admit, export, kinds, urls
from brabble.engine import proxy as proxies
from brabble.engine.crawler import Crawler
from brabble.engine.learn import Harvest, Learner
from brabble.engine.sites import Sites
from brabble.engine.store import Store, where

from . import recipe as recipes



def _quiet(_):
    pass


class Orbweaver:
    """`recipe` is a file, YAML text or a mapping. `database` is the path of a SQLite file, made when it is not there, or
    postgresql://...; without one, DISCOVER_DATABASE_URL, else orbweaver.db beside the recipe.
    `preview` needs no database. `web` replaces the network, for tests.
    `proxy` is where requests go out: 'http://name:password@host:8080', 'socks5://host:1080', or False for straight. Without
    one, the recipe's `proxy:` holds, then ORBWEAVER_PROXY. Set `orb.proxy` at any time: the next call follows it."""
    def __init__(self, recipe, database=None, *, browser=True, browsers=1, out=None, web=None, folder=None, proxy=None, no_proxy=None):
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
            got = s.harvest(self.profile, max_pages=pages, workers=8, aim=new)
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

    def vote(self, up=(), down=()):
        """Links of records that belong, and of some that do not. Every record is judged again by them at once."""
        if not kinds.of(self.profile):
            raise recipes.RecipeError(["votes need something to tell apart: add 'skip:' to the recipe"])
        said = {**dict.fromkeys(up, True), **dict.fromkeys(down, False)}
        with self._store().connect() as conn:
            found = {r["url"]: r["canonical"] for r in conn.execute("SELECT canonical->>'url' AS url, canonical FROM entities WHERE profile=%s AND status<>'merged' "
                                                                    "AND canonical->>'url' = ANY(%s)", (self.name, list(said)))}
            n = kinds.teach(self.profile, [(found[u], w) for u, w in said.items() if u in found])
            got = admit.review(conn, self.profile) if n else {"let_in": 0, "trimmed": 0}
        return {"learned": n, "let_in": got["let_in"], "taken_out": got["trimmed"], "not_found": [u for u in said if u not in found]}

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
