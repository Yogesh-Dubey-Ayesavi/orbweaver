"""The learned-site crawl: learn new addresses, harvest known ones, relearn what drifted.

    learn    bare addresses -> plans in `site_plans` (uses a browser, once per site)
    harvest  plans -> observations and entities (plain requests, sites in parallel)

A harvest can be stopped at any moment, by a crash too. Each site's list is kept when it has been read and each record
when it is done; the same command given again goes on from there, and asks for nothing twice (see runs.py).

Records go through the same ingest as everything else, so matching, provenance, history and expiry apply.
A site that fails, or whose output stops looking like what was learned, is relearned on the spot; if that
does not help it is marked and the others carry on.
"""
import hashlib
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from urllib.parse import unquote, urlsplit

from lxml import etree, html as lhtml

from . import normalize as N
from . import admit, facts, kinds, match, score, signup, urls
from .ingest import ROW, expire, ingest, rebuild_entity, sweep
from .learn import LISTY, SURE, UNPROVEN, Harvest, Learner, marked_up, site
from .runs import Journal, alone
from .store import J, register_profile

DAY_BOUND = {"startDate", "endDate", "doorTime", "offers", "entry_fee", "eventStatus", "previousStartDate", "remainingAttendeeCapacity", signup.CLOSES}      # facts of one day of a thing held on many


# Places that host everything: a link there says nothing about the site as a source of lists.
GENERAL = {"x.com", "twitter.com", "linkedin.com", "facebook.com", "instagram.com", "youtube.com", "youtu.be", "t.me", "telegram.org",
           "discord.com", "discord.gg", "github.com", "google.com", "goo.gl", "bit.ly", "medium.com", "wikipedia.org", "whatsapp.com",
           "wa.me", "apple.com", "reddit.com", "tiktok.com", "notion.site", "notion.so", "linktr.ee", "forms.gle", "slack.com", "zoom.us",
           "typeform.com", "mailchi.mp", "substack.com", "pinterest.com", "archive.org", "threads.net", "bsky.app", "vimeo.com", "amazon.com"}


def shared_names(fresh, name_field):
    """Names one list gives to many different records: a heading read as every row's name ('AI Events' over 40
    summits), not the name of any one of them. Rows that share a name but are all on one website (a weekly meetup, one
    group's launch held in many towns) are a real series and keep it; a heading over links to many websites does not."""
    rows = [x[1] for x in fresh if isinstance(x, tuple) and len(x) > 1 and isinstance(x[1], dict)]
    by = defaultdict(list)
    for f in rows:
        name = N.label(f.get(name_field)).strip().lower()
        if name:
            by[name].append(f)
    out = set()
    for name, fs in by.items():
        if len(fs) < 3 or len(fs) * 2 < len(rows) or len({f.get("url") for f in fs}) < 3:
            continue
        if len({site(str(f.get("url") or "")) for f in fs}) >= 3:
            out.add(name)
    return out


def said(fields):
    """A short mark of what a list says about one record."""
    return hashlib.sha256(N.jdump({k: v for k, v in fields.items() if not k.startswith("_")}).encode()).hexdigest()[:20]


class Aim:
    """How many new records a run is after (0: all). Counts those worth listing, across all sites together."""
    def __init__(self, most):
        self.most, self.got, self.left, self._lock = most, 0, 0, threading.Lock()

    def wanted(self):
        with self._lock:
            if self.most and self.got >= self.most:
                self.left += 1
                return False
            return True

    def came(self, good):
        with self._lock:
            self.got += bool(good)


class Sites:
    def __init__(self, store, fetcher, out=print, clock=None, renderer=None):
        from .run import _now
        self.store, self.f, self.out, self.clock, self.r = store, fetcher, out, clock or _now, renderer
        self._counting = threading.Lock()
        self.breath = 3              # seconds before a list that gave nothing is asked once more

    # ---- learn ------------------------------------------------------------------------------------------
    def learn(self, profile, addresses, again=False, workers=1, rest=None):
        """Sites side by side, each worker with a browser of its own; addresses of one site stay in one worker."""
        with self.store.connect() as conn:
            register_profile(conn, profile)
        if rest and not again:                  # looked at lately without success: looking again so soon costs the same and gives the same
            with self.store.connect() as conn:
                tried = {r["url_key"] for r in conn.execute("SELECT url_key FROM site_plans WHERE profile=%s AND status IN ('empty','failed','blocked') AND learned_at > %s",
                                                            (profile.name, self.clock() - score.age(rest)))}
            addresses = [u for u in addresses if urls.url_key(u) not in tried]
        groups = defaultdict(list)
        for url in dict.fromkeys(addresses):
            groups[site(url)].append(url)
        if workers <= 1 or len(groups) < 2:
            return self._learn(profile, [u for g in groups.values() for u in g], again, self.r)
        todo, done, lock = list(groups.values()), Counter(), threading.Lock()

        def work(_):
            r = self.r.another() if self.r else None
            try:
                while True:
                    with lock:
                        if not todo:
                            return
                        group = todo.pop(0)
                    got = self._learn(profile, group, again, r)
                    with lock:
                        done.update(got)
            finally:
                if r:
                    r.__exit__()
        with ThreadPoolExecutor(workers) as pool:
            list(pool.map(work, range(workers)))
        return done

    def _learn(self, profile, addresses, again, renderer):
        done = Counter()
        with self.store.connect() as conn:
            conn.autocommit = True
            for url in addresses:
                key = urls.url_key(url)
                row = conn.execute("SELECT status, learned_at FROM site_plans WHERE profile=%s AND url_key=%s", (profile.name, key)).fetchone()
                if row and not again and row["status"] in ("learned", "retired"):
                    done["known"] += 1
                    continue
                t = time.monotonic()
                try:
                    got = Learner(profile, self.f, renderer, self.clock()).learn(url)
                except Exception as exc:  # noqa: BLE001 - one odd site must not stop the rest
                    got = {"status": "failed", "reason": f"{type(exc).__name__}: {str(exc)[:150]}", "steps": []}
                self.save(conn, profile, url, got)
                done[got["status"]] += 1
                best = (got.get("plans") or [{}])[0]
                what = f"{best['access']}, {best['stats']['good']} live records on the first page, {len(got['plans'])} list(s)" if best else got.get("reason")
                self.out(f"{got['status']:8} {url[:70]:70} {time.monotonic() - t:4.0f}s  {what}")
        return done

    def save(self, conn, profile, url, got):
        conn.execute(
            "INSERT INTO site_plans(profile, url_key, url, status, reason, plan, steps, learned_at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s) "
            "ON CONFLICT (profile, url_key) DO UPDATE SET status=EXCLUDED.status, reason=EXCLUDED.reason, "
            "plan=COALESCE(EXCLUDED.plan, site_plans.plan), steps=EXCLUDED.steps, learned_at=EXCLUDED.learned_at, retired_at=NULL, "
            "judged_from=CASE WHEN site_plans.status='retired' THEN EXCLUDED.learned_at ELSE site_plans.judged_from END",
            (profile.name, urls.url_key(url), url, got["status"], got.get("reason"),
             J({"plans": got["plans"]}) if got.get("plans") else None, J(got.get("steps") or []), self.clock()))

    # ---- seek -------------------------------------------------------------------------------------------
    def seek(self, profile, limit=30):
        """Addresses worth learning that nobody listed: sites that pages we already hold link to, in words that
        name the subject, and sites that host several of the records we know. [(address, why)], best first."""
        h = Harvest(profile, self.f, self.clock())
        refs, best, hosted = defaultdict(set), {}, defaultdict(set)
        with self.store.connect() as conn:
            known = {site(r["url"]) for r in conn.execute("SELECT url FROM site_plans WHERE profile=%s", (profile.name,))} | GENERAL
            for r in conn.execute("SELECT canonical->>%s AS name, canonical->>'url' AS url FROM entities WHERE profile=%s AND canonical->>'url' LIKE 'http%%'",
                                  (profile.name_field, profile.name)):
                # yearly editions of one thing on its own site are one name; a site that is a source holds many
                hosted[site(r["url"])].add(re.sub(r"[\W\d_]+|\b[ivx]+\b", "", (r["name"] or "").lower())[:12])
            ids = [r["id"] for r in conn.execute("SELECT id FROM documents WHERE status=200 AND body IS NOT NULL ORDER BY id DESC LIMIT 3000")]
            for i in ids:
                d = conn.execute("SELECT url, final_url, body FROM documents WHERE id=%s", (i,)).fetchone()
                base = d["final_url"] or d["url"]
                try:
                    root = lhtml.fromstring(bytes(d["body"]).decode("utf-8", "replace"))
                except (etree.ParserError, ValueError):
                    continue
                for a in root.xpath("//a[@href]"):
                    u = urls.absolute(base, a.get("href"))
                    if not u or site(u) in known or site(u) == site(base):
                        continue
                    words = re.sub(r"[-_/.]", " ", f"{a.text_content()[:80]} {urls.host(u)} {unquote(urlsplit(u).path)}")
                    if not any(rx.search(words) for rx in h.ex.include):
                        continue
                    s = site(u)
                    refs[s].add(site(base))
                    path = urlsplit(u).path
                    rank = (bool(LISTY.search(path)) and path.count("/") <= 3, -len(path))
                    if s not in best or rank > best[s][0]:
                        best[s] = (rank, u if rank[0] else f"{urlsplit(u).scheme}://{urlsplit(u).hostname}/")
        out = []
        for s in set(refs) | {s for s, e in hosted.items() if len(e) >= 3 and s not in known}:
            n, m = len(refs.get(s, ())), len(hosted.get(s, ()))
            # one page linking to one event's own site is not a source; several records, or a list-like address, is
            if m >= 3 or n >= 2 or (s in best and best[s][0][0]):
                out.append((m * 2 + n * 2 + (s in best and best[s][0][0]) * 2, best[s][1] if s in best else f"https://{s}/", f"hosts {m} known records, linked from {n} sites"))
        return [(u, why) for _, u, why in sorted(out, key=lambda x: (-x[0], x[1]))[:limit]]

    # ---- crawl ------------------------------------------------------------------------------------------
    def crawl(self, profile, only=None, pages=150, workers=12, resign="3d"):
        """Walk the sites page by page, from their sitemaps and links, then judge what was found (see explore.py)."""
        from .explore import Explorer
        run_id, total = Explorer(profile, self.store, self.f, self.r, self.out, self.clock, GENERAL).run(only, pages, workers)
        total.update(self.signups(profile, run_id, self.clock(), every=resign))
        with self.store.connect() as conn:
            total.update({k: v for k, v in admit.review(conn, profile).items() if v})
        self.out(f"[{profile.name}:crawl] " + ", ".join(f"{k}={v}" for k, v in sorted(total.items())))
        return total

    # ---- harvest ----------------------------------------------------------------------------------------
    def harvest(self, profile, only=None, max_pages=120, details=1500, workers=8, signup_minutes=25, aim=None, reread=False, lacking=False):
        """Run every learned plan. `details` caps how many records per site get their own page or call read.
        What is new is read first. What we hold is read again only when its list says something else about it, when its
        day was not announced yet, or after `crawl.reread_after`; `reread` reads all. With an `aim`, no more new
        records are begun once that many worth listing came in; the others are first in line next time."""
        aim = profile.crawl["aim"] if aim is None else aim
        t0 = time.monotonic()
        with self.store.connect() as conn, alone(conn, profile, "harvest"):
            conn.autocommit = True
            register_profile(conn, profile)
            journal = Journal.begin(self.store, conn, profile, "harvest", self.clock(), {"only": sorted(only or []), "reread": reread, "lacking": lacking})
            run_id, now = journal.run_id, journal.now
            if journal.resumed:
                self.out(f"  going on with run {run_id} of {now:%d %b %H:%M}: {len(journal.lists)} lists and {len(journal.done)} records are done")
            rows = conn.execute("SELECT * FROM site_plans WHERE profile=%s AND plan IS NOT NULL AND (status IN ('learned','drifted') "
                                "OR (status='retired' AND retired_at <= %s)) ORDER BY url",
                                (profile.name, now - score.age(profile.site_scoring["recheck_after"]))).fetchall()
            rows = [r for r in rows if not only or any(o in r["url"] for o in only)]
            total, claimed, stages, mark = Counter(), {}, {}, [t0]

            def took(stage):
                stages[stage], mark[0] = round(time.monotonic() - mark[0]), time.monotonic()
            # sites side by side, one thread per site; those that need a browser share the few there are (crawler.py).
            # The order of the results decides which address keeps a record two of them list: plain ones first.
            drawn = lambda r: any(p["access"] in ("rendered", "watched") for p in r["plan"]["plans"])      # noqa: E731
            by_site = {}
            for r in sorted(rows, key=drawn):
                by_site.setdefault((drawn(r), site(r["url"])), []).append(r)

            def read(rs):
                out = []
                for r in rs:
                    kept = journal.list_of(r)
                    if kept is None:
                        try:
                            r, kept = self._repair(conn, profile, r, self._list(profile, r, max_pages, self.r, now), max_pages, now)
                        except Exception as exc:  # noqa: BLE001 - one odd site must not end the run
                            kept = [], Counter({"note": f"{type(exc).__name__}: {str(exc)[:80]}"}), f"{type(exc).__name__}: {str(exc)[:100]}"
                        journal.keep_list(r, kept)
                    out.append((r, kept))
                return out
            with ThreadPoolExecutor(workers) as pool, ThreadPoolExecutor(max(1, sum(d for d, _ in by_site))) as opened:
                jobs = [(opened if d else pool).submit(read, rs) for (d, _), rs in by_site.items()]
                results = [x for j in jobs for x in j.result()]
            took("list")
            work, listed = [], {}
            for r, (recs, stats, _) in results:
                fresh = []
                mine = listed.setdefault(r["url_key"], set())
                for plan, f, raws, row in recs:      # two addresses can lead to the same list: first one keeps it
                    k = urls.url_key(f["url"]) if f.get("url") and not urls.is_generic(f["url"]) else f"{N.label(f.get(profile.name_field)).lower()}|{f.get('startDate')}"
                    mine.add(k)
                    if k not in claimed:
                        claimed[k] = r["url"]
                        fresh.append((plan, f, raws, row, k))
                work.append((r, fresh, stats))
            # records side by side too, by the website each one's own page is on: a list can lead to hundreds of them
            jobs, eyes = defaultdict(list), Harvest(profile, self.f, now)
            known, same = {} if reread else self._known(conn, profile, now), []
            held_ids = {o["source_id"] for o in conn.execute("SELECT source_id FROM observations WHERE profile=%s", (profile.name,))}
            news, sorts = Aim(aim), kinds.of(profile)
            news.got = journal.came(conn)
            if sorts:
                sorts.load(conn)
            for r, fresh, stats in work:
                unwanted = {n for n, no in enumerate(sorts.clear_no([N.label(x[1].get(profile.name_field)) for x in fresh])) if no} if sorts else set()
                for n, item in enumerate(fresh):
                    sid = f"site:{site(r['url'])}|{item[4]}"
                    if sid in journal.done:
                        continue
                    if n in unwanted and sid not in held_ids:
                        stats["other_kinds"] += 1          # plain from its name: no page of it is opened
                        continue
                    if known.get(sid) == said(item[1]):
                        same.append(sid)
                        continue
                    stats["new"] += sid not in held_ids
                    jobs[urls.host(item[1].get("url") or r["url"])].append((r, fresh, stats, n, sid not in held_ids))
            for g in jobs.values():
                g.sort(key=lambda x: not x[4])
            if same:
                conn.execute("UPDATE observations SET last_seen=%s WHERE profile=%s AND source_id = ANY(%s)", (now, profile.name, same))
                conn.execute("UPDATE entities SET last_seen=%s WHERE id IN (SELECT entity_id FROM observations WHERE profile=%s AND source_id = ANY(%s))", (now, profile.name, same))
                total["unchanged"] = len(same)
            lanes = lambda host: self.f.limiter.lanes(host) if hasattr(self.f, "limiter") else 1      # noqa: E731
            parts = [g[i::lanes(host)] for host, g in jobs.items() for i in range(lanes(host)) if g[i::lanes(host)]]
            with ThreadPoolExecutor(workers) as pool:
                list(pool.map(lambda group: self._ingest(profile, eyes, group, run_id, now, details, total, news, journal),
                              sorted(parts, key=len, reverse=True)))      # the longest first, so none is left for last
            if sorts:
                sorts.save(conn)
            took("details")
            if news.left:
                total["new_left_for_next_run"] = news.left
            st = Counter()
            with self.store.connect() as tx:
                total["joined"] += sweep(tx, profile, now)
                expire(tx, profile, run_id, now, st)
            for r, fresh, stats in work:
                conn.execute("UPDATE site_plans SET stats=%s, harvested_at=%s WHERE profile=%s AND url_key=%s",
                             (J({**stats, "new_here": len(fresh)}), now, profile.name, r["url_key"]))
                self.out(f"  {r['url'][:66]:66} pages={stats['pages']:3} rows={stats['rows']:4} live={stats['kept']:4} "
                         f"unique={len(fresh):4} new={stats['new']:4} details={stats['details']:4} off_topic={stats['off_topic']:3}" + (f" other_kinds={stats['other_kinds']}" if stats["other_kinds"] else "") + (f"  ! {stats['note']}" if stats.get("note") else ""))
            total.update(self.signups(profile, run_id, now, workers, only=only, minutes=signup_minutes, lacking=lacking, journal=journal))
            took("signups")
            total.update({k: v for k, v in admit.review(conn, profile).items() if v})
            self._remember(conn, profile, run_id, now, results, listed)
            for url, what in score.review(conn, profile, now, only=set(listed)):
                total["retired" if what.startswith("retired") else "readmitted"] += 1
                self.out(f"  {url[:66]:66} {what}")
            total.update(st)
            total["sites"], total["seconds"] = len(rows), round(time.monotonic() - t0)
            conn.execute("UPDATE runs SET finished_at=%s, status='done', stats=%s WHERE id=%s", (self.clock(), J(dict(total)), run_id))
            journal.close(conn)
        self.out("  seconds: " + ", ".join(f"{k}={v}" for k, v in stages.items()))
        self.out(f"[{profile.name}:harvest] " + ", ".join(f"{k}={v}" for k, v in sorted(total.items())))
        return total

    def _remember(self, conn, profile, run_id, now, results, listed):
        """One line of history per address. A record is a site's own when no other site listed or held it."""
        of_key, seen_first, filled, hosts = {}, {}, {}, defaultdict(set)
        rich = [k for k in profile.schema.props if k not in (profile.name_field, "url", "edition", "eventAttendanceMode") and not profile.schema.props[k].stated]
        for o in conn.execute("SELECT o.source_id, o.entity_id, o.lead_url, o.url, o.first_seen, o.fields FROM observations o "      # only what is listed counts
                              "JOIN entities e ON e.id=o.entity_id WHERE o.profile=%s AND e.published", (profile.name,)):
            e = o["entity_id"]
            if o["source_id"].startswith("site:"):
                host, _, k = o["source_id"][5:].partition("|")
                of_key[k], seen_first[k] = e, o["first_seen"]
                filled[k] = sum(1 for p in rich if p in o["fields"]) / max(1, len(rich))
                hosts[e].add(host)
            elif not o["source_id"].startswith("detail:"):
                hosts[e].add(site(o["lead_url"] or o["url"] or ""))
        for r, _ in results:
            for k in listed[r["url_key"]] & of_key.keys():
                hosts[of_key[k]].add(site(r["url"]))
        for r, (_, stats, why) in results:
            keys = listed[r["url_key"]] & of_key.keys()
            conn.execute("INSERT INTO site_history(profile, url_key, run_id, at, ok, requests, live, only_here, new, fill, note) "
                         "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)",
                         (profile.name, r["url_key"], run_id, now, not why, stats["pages"] + stats["details"], len(keys),
                          len({of_key[k] for k in keys if len(hosts[of_key[k]]) == 1}), sum(1 for k in keys if seen_first[k] >= now),
                          sum(filled[k] for k in keys) / len(keys) if keys else 0.0, why))

    def _known(self, conn, profile, now):
        """{source id: what its list said} of the records that need not be read again yet."""
        out, since = {}, now - score.age(profile.crawl["reread_after"])
        for o in conn.execute("SELECT o.source_id, o.evidence->%s AS row FROM observations o JOIN entities e ON e.id=o.entity_id "
                              "WHERE o.profile=%s AND o.evidence ? %s AND NOT e.canonical ?| %s", (ROW, profile.name, ROW, [r["later"]["status"] for r in profile.rules.values() if r.get("later")])):
            if datetime.fromisoformat(o["row"]["read"]) > since:
                out[o["source_id"]] = o["row"]["raw"]
        return out

    def _list(self, profile, r, max_pages, renderer, now):
        """([(plan, fields, raws, row)], stats, why it drifted or None)"""
        h, out, stats, why = Harvest(profile, self.f, now), [], Counter(), None
        limit = profile.crawl["site_minutes"]
        h.until = time.monotonic() + 60 * limit if limit else None
        for plan in r["plan"]["plans"]:
            try:
                recs, st = h.listing(plan, max_pages, renderer)
            except Exception as exc:  # noqa: BLE001
                why = why or f"{type(exc).__name__}: {str(exc)[:100]}"
                continue
            stats.update(st)
            why = why or h.drifted(plan, recs, st)
            if st["cut_short"]:
                stats["note"] = f"page {st['pages']} did not answer: the list may be longer"
            out += [(plan, *x) for x in recs]
        return out, stats, why

    def _repair(self, conn, profile, r, res, max_pages, now):
        if not res[2]:
            if r["status"] == "drifted":             # it only stumbled last time
                conn.execute("UPDATE site_plans SET status='learned', reason=NULL WHERE profile=%s AND url_key=%s", (profile.name, r["url_key"]))
            return r, res
        note = f"changed ({res[2]})"
        if profile.crawl["repair"] == "later":       # noted; `learn --unread` looks at it again, outside the run
            conn.execute("UPDATE site_plans SET status='drifted', reason=%s WHERE profile=%s AND url_key=%s", (res[2], profile.name, r["url_key"]))
            res[1]["note"] = note
            return r, res
        time.sleep(self.breath)                       # no answer once is not a new design: ask again before believing it
        again = self._list(profile, r, max_pages, self.r, now)
        if not again[2]:
            return r, again
        if self.r:
            self.f.forget(r["url"])
            eyes = Learner(profile, self.f, self.r, now)
            eyes.stay = True                          # it had a list of its own: another one is not its replacement
            got = eyes.learn(r["url"])
            if got["status"] == "learned":
                self.save(conn, profile, r["url"], got)
                r = {**r, "plan": {"plans": got["plans"]}}
                res = self._list(profile, r, max_pages, self.r, now)
                res[1]["note"] = note + ", relearned"
                return r, res
        conn.execute("UPDATE site_plans SET status='drifted', reason=%s WHERE profile=%s AND url_key=%s", (res[2], profile.name, r["url_key"]))
        res[1]["note"] = note
        return r, res

    def _ingest(self, profile, h, group, run_id, now, details, total, news, journal):
        """Read and save the records of one website, each given as (address, its list, its counts, place in the list)."""
        want = [k for k in h.rich if k not in ("themes",)]
        limit = profile.crawl["site_minutes"]
        stop = time.monotonic() + 60 * limit if limit else None
        heading = {id(fresh): shared_names(fresh, profile.name_field) for _, fresh, *_ in group}
        for r, fresh, counts, n, is_new in group:
            if heading[id(fresh)] and N.label(fresh[n][1].get(profile.name_field)).strip().lower() in heading[id(fresh)]:
                with self._counting:
                    total["heading_as_name"] += 1      # the list's own heading was read as every row's name
                continue
            if stop and time.monotonic() > stop:
                with self._counting:
                    total["left_for_next_run"] += 1
                continue
            if is_new and not news.wanted():
                continue
            plan, f, raws, row, key = fresh[n]
            listed_as, at = said(f), None if n >= details and not plan.get("undated") else True
            host, local, stats, sid = site(r["url"]), Counter(), Counter(), f"site:{site(r['url'])}|{key}"
            try:
                extra, xraw = {}, {}
                if row.get(UNPROVEN):
                    extra, xraw, head = h.proof(f["url"], next((o[1]["url"] for o in fresh if o[1].get("url") and o[1]["url"] != f["url"]
                                                                and site(o[1]["url"]) == site(f["url"])), None))
                    if not h.proven({**{k: v for k, v in extra.items() if k in profile.schema.props}, **f}, row, head):
                        stats["off_topic"] += 1
                        if head is not None:
                            self._disown(profile, h.candidate(f, raws, host, key).source_id, run_id, now)
                        journal.finish(None, sid)
                        continue
                    for k in [k for k in f if plan["columns"].get(k, {}).get("score", 1) <= 0.5]:     # guessed by shape on a list about other things
                        f.pop(k)
                elif (n < details or plan.get("undated")) and any(k not in f for k in want) and (plan.get("detail") or {}).get("access"):
                    extra, xraw, at = h.detail(plan, f, row)
                    stats["details_unread"] += at is None
                    stats["details"] += bool(extra)
                for k in extra.get(SURE, ()):
                    f, raws = {x: v for x, v in f.items() if x != k}, {x: v for x, v in raws.items() if x != k}
                merged = {**{k: v for k, v in extra.items() if k in profile.schema.props}, **f}
                for k in facts.said_as(profile, "prose"):
                    if len(str(extra.get(k) or "")) > len(str(f.get(k) or "")):      # the list had a teaser, the page the text
                        merged[k], raws = extra[k], {x: v for x, v in raws.items() if x != k}
                if plan.get("undated") and not h.live(merged):
                    stats["over"] += 1
                    journal.finish(None, sid)
                    continue
                sorts = kinds.of(profile)
                if sorts and is_new and sorts.tell(merged, profile.name_field)[1]:
                    stats["other_kinds"] += 1
                    journal.finish(None, sid)
                    continue
                c = h.candidate(merged, {**xraw, **raws}, host, key)
                if merged.get("startDate") and merged.get("endDate") and str(merged["startDate"])[:10] > str(merged["endDate"])[:10]:
                    c.fields.pop("startDate"), c.evidence.pop("startDate", None)      # it cannot start after it ends
                how = "its own words" if h.on_topic(merged, {}, False) else "its own page" if row.get(UNPROVEN) \
                    else "a list whose records show it" if plan["topical"] else None
                if how:
                    c.evidence[admit.CATEGORY] = {"raw": how, "method": "learned"}
                if at is not None:                    # its page did not answer: not read, so asked again next time
                    c.evidence[ROW] = {"raw": listed_as, "method": "learned", "read": now.isoformat()}
                errors = profile.schema.validate(c.fields)
                for k in [k for k in list(c.fields) if any(e.startswith(f"{k}:") or e.startswith(f"{k}.") for e in errors)]:
                    c.fields.pop(k), c.evidence.pop(k, None)           # a value of the wrong shape is dropped, not the record
                with self.store.tx() as tx:
                    ingest(tx, profile, c, url=f.get("url") or r["url"], origin=f.get("url") or r["url"], doc_key=None, priority=2,
                           lead_url=r["url"], content_hash=hashlib.sha256(N.jdump(c.fields).encode()).hexdigest(),
                           run_id=run_id, now=now, stats=local)
                    journal.finish(tx, sid)            # with the record or not at all
                    if is_new and local["new_entities"]:
                        e = tx.execute("SELECT e.held FROM entities e JOIN observations o ON o.entity_id=e.id WHERE o.profile=%s AND o.source_id=%s", (profile.name, c.source_id)).fetchone()
                        news.came(set(e["held"] or []) <= {f"no {signup.LINK}"})          # the link is looked for after this
            except Exception as exc:  # noqa: BLE001
                local["ingest_errors"] += 1
                with self._counting:
                    counts["note"] = f"ingest: {str(exc)[:80]}"
            finally:
                with self._counting:
                    counts.update(stats)
                    total.update(local)

    # ---- sign-ups ---------------------------------------------------------------------------------------
    def signups(self, profile, run_id=None, now=None, workers=8, every="3d", renders=80, only=None, minutes=25, lacking=False, journal=None):
        """Read each record's own page for where and until when one signs up. Not for records that are
        held for what they are (a barred name, an impossible date), and not again within `every`. A site whose pages are drawn by script is opened in the browser: once,
        when its button opens in place (so it does on all its pages); page by page, at most `renders`, when it leads away.
        The same pages are asked for the other facts a record lacks (facts.py). What is not reached in `minutes` is first in line next time: one slow site cannot hold up the run.
        `lacking`: pages of records without a closing date are read again whenever they were last read."""
        n, now, stop = Counter(), now or self.clock(), time.monotonic() + 60 * minutes
        want = [f for f in (signup.LINK, signup.CLOSES) if f in profile.schema.props]
        if signup.LINK not in want:
            return n
        soft = {f"no {f}" for f in want}
        with self.store.connect() as conn:
            todo = {}
            for e in conn.execute(
                    "SELECT e.id, e.canonical, e.held, o.last_fetched, o.fields AS own, o.evidence AS own_ev FROM entities e LEFT JOIN observations o ON o.entity_id=e.id AND o.source_id='detail:signup|' || e.id "
                    "WHERE e.profile=%s AND e.status='active' AND e.canonical->>'url' LIKE 'http%%' ORDER BY e.id", (profile.name,)).fetchall():
                why = admit.judge(profile, e["canonical"], [], now)
                if only and not any(o in e["canonical"]["url"] for o in only):
                    continue
                if journal and f"signup|{e['id']}" in journal.done:
                    continue
                why = [w for w in why if w not in soft and w != kinds.NOT and "right category" not in w and "important" not in w and not (w.startswith("no ") and w != "no real name")]
                if not why and (e["last_fetched"] is None or e["last_fetched"] < now - score.age(every) or (lacking and not e["canonical"].get(signup.CLOSES) and not e["canonical"].get("deadline_status"))):
                    todo.setdefault(site(e["canonical"]["url"]), []).append(e)
        eyes, browser, left = Harvest(profile, self.f, now), threading.Lock(), [renders]

        def rendered(url):
            with browser:
                if not self.r or left[0] <= 0:
                    return None
                left[0] -= 1
            v = self.r.visit(url, interact=False)
            return signup.parse(v.html) if v.html else None

        def one_site(group):
            in_place = leads_away = None
            for e in group:
                if time.monotonic() > stop:
                    n["signup_pages_left"] += 1
                    continue
                try:
                    c, url = e["canonical"], e["canonical"]["url"]
                    read = lambda t: eyes.sem.value(signup.CLOSES, signup.CLOSES, t, eyes.ctx(url))      # noqa: B023, E731
                    got, raws = {}, {}
                    own = e["own"] or {}                             # what an earlier reading of this page gave
                    told = c.get(signup.CLOSES) and not own.get(signup.CLOSES)      # the closing date is known from elsewhere
                    r = self.f.fetch(url)
                    n["signup_pages"] += 1
                    page = r.body.decode("utf-8", "replace") if r.ok and r.body else ""
                    root = signup.parse(page) if page else None
                    link, said = signup.button(root, r.final_url or url) if root is not None else (None, None)
                    if not link and root is not None:                # a page that only lists it: the organiser's own site has the button
                        home, how = signup.official(root, r.final_url or url)
                        if home:
                            r1 = self.f.fetch(home)
                            n["official_sites_read"] += 1
                            front = signup.parse(r1.body.decode("utf-8", "replace")) if r1.ok and r1.body else None
                            link, said = signup.button(front, r1.final_url or home) if front is not None else (None, None)
                            link, said = (link, f"{said} ({urls.host(home)})") if link else (home, how)
                    if not link and page and in_place:
                        link, said = url, in_place
                    elif not link and page and in_place is None:
                        drawn = rendered(url)
                        link, said = signup.button(drawn, url) if drawn is not None else (None, None)
                        if link and urls.url_key(link) == urls.url_key(url):
                            in_place = said
                        elif link:
                            leads_away = True
                        elif not leads_away:
                            in_place = False if len([1 for x in group if x is e or x["id"] < e["id"]]) >= 3 else None   # three pages without one: stop looking
                    before = c.get(signup.LINK)
                    if link and before and site(link) == site(url) != site(before) and before != own.get(signup.LINK) and not signup.CHAT.search(urls.host(before)):
                        link = None                                  # a listing's own page never replaces the organiser's address
                    if link:
                        got[signup.LINK], raws[signup.LINK] = link, said
                    # what the record lacks, or has only from an earlier reading of this page
                    have = {k: v for k, v in c.items() if not (k in facts.said_as(profile) and own.get(k) == v)}
                    if page:
                        more, told_by = facts.fill(eyes, page, r.final_url or url, c.get(profile.name_field), have)
                        got.update(more), raws.update(told_by)
                        more, told_by = marked_up(eyes, page.encode(), r.final_url or url, c.get(profile.name_field))
                        if str(more.get("startDate") or "")[:10] != str(c.get("startDate") or "")[:10]:       # another day of the same thing: its times and tickets are not this one's
                            more = {k: v for k, v in more.items() if k not in DAY_BOUND}
                        for k, v in more.items():        # its markup: what only markup gives, what is lacking, and a whole place for a bare word
                            if profile.schema.props[k].stated or (k not in (profile.name_field, "url") and c.get(k) in (None, "", []) and k not in got) \
                                    or (isinstance(v, dict) and isinstance(c.get(k), str) and v.get("address")):
                                got[k], raws[k] = v, told_by.get(k)
                                n["markup_facts"] += 1
                    if root is not None and signup.CLOSES in want and not told:
                        day, said = signup.closes(root, page, read)
                        end = c.get(profile.expiration.get("field") or "") or c.get("startDate")
                        if day and (not end or str(day)[:10] <= str(end)[:10]):          # entries cannot close after it is over
                            got[signup.CLOSES], raws[signup.CLOSES] = day, said
                    away = link or c.get(signup.LINK)
                    lacks = facts.missing(profile, {**have, **got})
                    if page and ((signup.CLOSES in want and not told and signup.CLOSES not in got) or lacks) and away and urls.url_key(away) != urls.url_key(url) \
                            and not signup.CHAT.search(urls.host(away)):
                        r2 = self.f.fetch(away)                  # where one signs up often says until when, even if the listing does not
                        n["signup_links_followed"] += 1
                        there = r2.body.decode("utf-8", "replace") if r2.ok and r2.body else ""
                        sheet = signup.parse(there) if there else None
                        day, said = signup.closes(sheet, there, read) if sheet is not None and not told and signup.CLOSES not in got else (None, None)
                        if sheet is not None and lacks and facts.about_it(sheet, c.get(profile.name_field), eyes.ex.include):
                            more, told_by = facts.fill(eyes, there, r2.final_url or away, c.get(profile.name_field), {**have, **got})
                            got.update(more), raws.update({k: f"{v} ({urls.host(away)})" for k, v in told_by.items()})
                        first, end = c.get("startDate"), c.get(profile.expiration.get("field") or "") or c.get("startDate")
                        near = not (day and first) or abs((N.to_aware(str(day)) - N.to_aware(str(first))).days) <= admit.OTHER_YEAR
                        if day and near and (not end or str(day)[:10] <= str(end)[:10]):
                            got[signup.CLOSES], raws[signup.CLOSES] = day, f"{said} ({urls.host(away)})"
                    if root is not None and signup.KIND in profile.schema.props and not told and signup.CLOSES not in got:
                        day, said = signup.hand_in(root, read)        # no day entries close: the last day to hand work in, if one joins by doing so
                        sched = None if day else signup.schedule_link(root, r.final_url or url)
                        if sched:
                            r3 = self.f.fetch(sched)
                            n["schedule_pages"] += 1
                            there = signup.parse(r3.body.decode("utf-8", "replace")) if r3.ok and r3.body else None
                            day, said = signup.hand_in(there, read) if there is not None else (None, None)
                        end = c.get(profile.expiration.get("field") or "") or c.get("startDate")
                        if day and (not end or (N.to_aware(str(day)) - N.to_aware(str(end), end_of_day=True)).days < 1):
                            got[signup.CLOSES], raws[signup.CLOSES], got[signup.KIND] = day, said, signup.BY_SUBMITTING
                    if root is not None:                             # what it says is still to come
                        said_so = [x.strip() for x in facts.visible_text(signup.parse(facts.trim(page))).split("\n") if x.strip()][:1500]
                        more, told_by = facts.statuses(profile, said_so, {**c, **got})
                        got.update(more), raws.update(told_by)
                    if signup.CLOSES in got and signup.KIND in profile.schema.props:
                        got.setdefault(signup.KIND, "registration")
                    if not page:
                        if journal:
                            journal.finish(None, f"signup|{e['id']}")
                        continue
                    n.update({f"{k}_found": 1 for k in got if k != signup.KIND})
                    if signup.CLOSES not in got and own.get(signup.CLOSES) and own.get(signup.KIND):
                        got[signup.KIND] = own[signup.KIND]
                    for k in [*want, *(k for k in facts.said_as(profile) if k not in have)]:            # not seen this time (drawn by script, a busy server): what was read before still stands
                        if k not in got and own.get(k) and not (k == signup.LINK and signup.PICTURE.search(own[k])):
                            got[k], raws[k] = own[k], (e["own_ev"].get(k) or {}).get("raw")
                            n[f"{k}_kept"] += 1
                    with self.store.tx() as tx:
                        cand = eyes.candidate(got, raws, "signup", e["id"], prefix="detail")
                        cand.source_id = f"detail:signup|{e['id']}"
                        ingest(tx, profile, cand, url=url, origin=r.final_url or url, doc_key=None, priority=0, lead_url=url,
                               content_hash=hashlib.sha256(N.jdump(got).encode()).hexdigest(), run_id=run_id, now=now, stats=Counter(), force_entity=e["id"])
                        if journal:
                            journal.finish(tx, f"signup|{e['id']}")
                except Exception as exc:  # noqa: BLE001 - one odd page must not end the run before its review
                    n["signup_errors"] += 1
                    self.out(f"    ! sign-up page {str((e['canonical'] or {}).get('url'))[:80]}:{type(exc).__name__}: {str(exc)[:100]}")
        with ThreadPoolExecutor(workers) as pool:
            lanes = lambda host: self.f.limiter.lanes(host) if hasattr(self.f, "limiter") else 1      # noqa: E731
            list(pool.map(one_site, sorted((g[i::lanes(h)] for h, g in todo.items() for i in range(lanes(h)) if g[i::lanes(h)]), key=len, reverse=True)))
        n["shared_links_dropped"] = self._unshare(profile, run_id, now)
        return n

    def _unshare(self, profile, run_id, now):
        """An address many differently named records give for signing up is the site's own, and is taken off them."""
        with self.store.connect() as tx:
            by = defaultdict(lambda: (set(), set()))
            for o in tx.execute("SELECT o.id, o.entity_id, o.fields->>%s AS link, e.canonical->>%s AS name, e.canonical->>'url' AS url FROM observations o "
                                "JOIN entities e ON e.id=o.entity_id WHERE o.profile=%s AND e.status='active' AND o.fields ? %s",
                                (signup.LINK, profile.name_field, profile.name, signup.LINK)):
                names, obs = by[urls.url_key(o["link"])]
                names.add(match.name_key(o["name"] or ""))
                obs.add((o["id"], o["entity_id"]))
            gone = {x for names, obs in by.values() if len(names) >= signup.SHARED for x in obs}
            for i, _ in gone:
                tx.execute("UPDATE observations SET fields = fields - %s::text, evidence = evidence - %s::text WHERE id=%s", (signup.LINK, signup.LINK, i))
            for e in {e for _, e in gone}:
                rebuild_entity(tx, profile, e, run_id, now, Counter())
        return len(gone)

    def _disown(self, profile, source_id, run_id, now):
        """Its page was read again and does not bear the category out: an earlier proof no longer holds."""
        with self.store.connect() as tx:
            o = tx.execute("UPDATE observations SET evidence = evidence - %s WHERE profile=%s AND source_id=%s AND evidence ? %s RETURNING entity_id",
                           (admit.CATEGORY, profile.name, source_id, admit.CATEGORY)).fetchone()
            if o:
                rebuild_entity(tx, profile, o["entity_id"], run_id, now, Counter())

    def due(self, profile):
        """Is there a learned site not harvested within the profile's `harvest_every`?"""
        before = self.clock() - score.age(profile.schedule["harvest_every"])
        with self.store.connect() as conn:
            return conn.execute("SELECT count(*) AS n FROM site_plans WHERE profile=%s AND status='learned' AND plan IS NOT NULL "
                                "AND (harvested_at IS NULL OR harvested_at < %s)", (profile.name, before)).fetchone()["n"]
