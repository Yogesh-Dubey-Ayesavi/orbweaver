"""One engine for every profile: queue, fetch, extract, save, refresh, expire.

A run for a profile (kind 'discover', 'refresh' or both as 'full'):
  1. seeds (profile sources), saved inputs and, for refresh, the pages of known listings go in a queue;
  2. each round fetches a batch (shared across profiles, conditional, rate-limited), extracts
     candidates, saves observations and adds newly found links, until the page budget is spent;
  3. entities past their expiration date are expired. Fetch results never expire anything.
"""
import glob
import hashlib
import json
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import proxy as ways
from . import urls
from .discover import links_from
from .extract import Extractor
from .fetch import Doc, FetchResult, HttpFetcher
from .ingest import expire, ingest
from .profile import parse_duration
from .store import J, Store, register_profile

TEXTUAL = ("html", "xml", "text", "json")
DETAIL_PRIORITY = 50      # an event's own page fills gaps; the listing it came from keeps the final word on name and dates
REGISTER_LINK = re.compile(r"\b(register|registration|apply|sign[ -]?up|rsvp|join)\b", re.I)
# Every run reports all of these, zero or not. "Downloaded" and "extracted" are counted apart.
STAT_KEYS = ("urls_discovered", "urls_queued", "pages_fetched", "pages_not_modified", "pages_reused", "pages_blocked",
             "pages_failed", "pages_unsupported", "docs_with_candidates", "docs_without_candidates", "extraction_errors",
             "candidates", "incomplete_candidates", "observations_new", "observations_updated", "new_entities",
             "updated_entities", "merges", "review_cases", "expirations", "ingest_errors", "local_documents",
             "details_queued", "details_enriched", "details_skipped")


def _now():
    return datetime.now(timezone.utc)


class Engine:
    def __init__(self, database_url, fetcher=None, clock=None, out=print):
        self.store = Store(database_url)
        self.store.init()
        self.fetcher, self.given, self.clock, self.out = fetcher, fetcher is not None, clock or _now, out
        self.shared = {}      # url_key -> FetchResult: one request per URL per invocation, shared by profiles

    # ---- public ----------------------------------------------------------------------
    def run(self, profiles, kind="full", inputs=None, scheduled=False, budget=None):
        self.shared = {}      # one request per URL per invocation; never carried over to the next
        if not self.given:
            c, out = [p.crawl for p in profiles], {ways.of(p) for p in profiles}
            if len(out) > 1:
                raise ways.ProxyError("these profiles use different proxies: run them one at a time")
            way = out.pop().ready(browser=False, host=next((urls.host(s["url"]) for p in profiles for s in p.sources), None)) if out else None
        if not self.given and (self.fetcher is None or self.fetcher.proxy != way):
            self.fetcher = HttpFetcher(min_delay=max(x["min_delay"] for x in c), timeout=max(x["timeout"] for x in c),
                                       retries=max(x["retries"] for x in c), respect_robots=any(x["respect_robots"] for x in c), proxy=way)
        return [self._run_profile(p, kind, inputs or [], scheduled, budget) for p in profiles]

    def due(self, profile, now=None):
        """Which scheduled phases are due: a full run counts for both."""
        now = now or self.clock()
        out = []
        with self.store.connect() as conn:
            for kind, kinds, key in (("discover", ("discover", "full"), "discover_every"),
                                     ("refresh", ("refresh", "full"), "refresh_every")):
                last = conn.execute("SELECT max(started_at) AS t FROM runs WHERE profile=%s AND kind = ANY(%s) AND status='done'",
                                    (profile.name, list(kinds))).fetchone()["t"]
                if last is None or now - last >= timedelta(seconds=parse_duration(profile.schedule[key])):
                    out.append(kind)
        return out

    def worker(self, profiles, tick=60, once=False, also=None):
        """`also(profile)` runs after the scheduled phases: the harvest of learned sites."""
        while True:
            for p in profiles:
                try:
                    for kind in self.due(p):
                        self.run([p], kind=kind, scheduled=True)
                    if also:
                        also(p)
                except Exception as exc:  # noqa: BLE001 - a database blip or one bad run: say so, try again next tick
                    self.out(f"[{p.name}:worker] ! {type(exc).__name__}: {str(exc)[:200]}")
            if once:
                return
            time.sleep(tick)

    # ---- one profile -------------------------------------------------------------------
    def _run_profile(self, profile, kind, inputs, scheduled, budget):
        t0, now = time.monotonic(), self.clock()
        stats = Counter({k: 0 for k in STAT_KEYS})
        failures = []
        ex = Extractor(profile)
        d = profile.discovery
        budget = budget or d["max_pages_per_run"]
        reuse = profile.crawl["reuse_seconds"]
        later_age = parse_duration(profile.schedule["refresh_every"]) if scheduled else reuse
        with self.store.connect() as conn:
            conn.autocommit = True
            register_profile(conn, profile)
            run_id = conn.execute("INSERT INTO runs(profile, kind, started_at, status) VALUES (%s,%s,%s,'running') RETURNING id",
                                  (profile.name, kind, now)).fetchone()["id"]
            queue, seen, per_domain = [], set(), Counter()
            allowed = {urls.host(s["url"]) for s in profile.sources} | {x.lower() for x in d["allow_domains"]}

            def enqueue(url, lead, priority, depth, how):
                key = urls.url_key(url)
                if key in seen:
                    return
                seen.add(key)
                queue.append({"url": url, "key": key, "lead": lead, "priority": priority, "depth": depth, "how": how})
                stats["urls_queued"] += 1
                if how == "link":
                    stats["urls_discovered"] += 1
                conn.execute("INSERT INTO queue(run_id, profile, url_key, url, lead_url, kind, priority, depth) "
                             "VALUES (%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                             (run_id, profile.name, key, url, lead, how, priority, depth))

            if kind in ("full", "discover"):
                for s in profile.sources:
                    enqueue(s["url"], s["url"], s["priority"], 0, "seed")
            detail_for = {}      # event-page url key -> the entity of the listing that links to it
            if kind == "details":
                for r in conn.execute("SELECT o.entity_id, o.fields->>'url' AS url, o.priority FROM observations o JOIN entities e ON e.id=o.entity_id "
                                      "WHERE o.profile=%s AND e.status='active' AND o.fields->>'url' LIKE 'http%%' AND o.source_id NOT LIKE 'detail:%%' "
                                      "ORDER BY o.priority, o.id", (profile.name,)):
                    key = urls.url_key(r["url"])
                    if key in detail_for or key in {urls.url_key(s["url"]) for s in profile.sources}:
                        continue
                    detail_for[key] = r["entity_id"]
                    enqueue(r["url"], r["url"], r["priority"] + DETAIL_PRIORITY, 0, "detail")
                    stats["details_queued"] += 1
            if kind in ("full", "refresh"):
                age = "" if not scheduled else " AND o.last_fetched < %s"
                params = [profile.name] + ([now - timedelta(seconds=parse_duration(profile.schedule["refresh_every"]))] if scheduled else [])
                for r in conn.execute("SELECT o.doc_url_key, min(o.url) AS url, min(o.lead_url) AS lead, min(o.priority) AS pr "
                                      "FROM observations o JOIN entities e ON e.id=o.entity_id WHERE o.profile=%s "
                                      "AND e.status='active' AND o.doc_url_key LIKE 'http%%'" + age + " GROUP BY o.doc_url_key "
                                      "ORDER BY min(o.priority), o.doc_url_key", params):
                    enqueue(r["url"], r["lead"], r["pr"], 0, "refresh")
            requests_made = 0
            while queue and requests_made < budget:
                queue.sort(key=lambda i: (i["priority"], i["depth"]))
                n = max(1, budget - requests_made)
                batch, queue = queue[:n], queue[n:]
                jobs, items = [], []
                for it in batch:
                    max_age = reuse if it["how"] == "seed" or not scheduled else later_age
                    row = conn.execute("SELECT * FROM documents WHERE url_key=%s", (it["key"],)).fetchone()
                    shared = self.shared.get(it["key"])
                    if shared is not None:
                        items.append((it, shared, row, "shared"))
                    elif row and row["status"] == 200 and (now - row["checked_at"]).total_seconds() < max_age:
                        items.append((it, None, row, "reused"))
                    elif per_domain[urls.host(it["url"])] >= max(d["max_pages_per_run"], 1):
                        conn.execute("UPDATE queue SET status='skipped', detail='domain budget' WHERE run_id=%s AND profile=%s AND url_key=%s",
                                     (run_id, profile.name, it["key"]))
                    else:
                        items.append((it, None, row, "fetch"))
                        jobs.append((len(items) - 1, it, row))
                requests_made += len(jobs)
                for _, it, _ in jobs:
                    per_domain[urls.host(it["url"])] += 1
                if jobs:
                    with ThreadPoolExecutor(profile.crawl["workers"]) as pool:
                        got = list(pool.map(lambda j: self.fetcher.fetch(
                            j[1]["url"], etag=(j[2] or {}).get("etag"), last_modified=(j[2] or {}).get("last_modified")), jobs))
                    for (idx, it, _), res in zip(jobs, got):
                        items[idx] = (it, res, items[idx][2], "fetch")
                        self.shared[it["key"]] = res
                for it, res, row, how in items:
                    self._handle(conn, profile, ex, it, res, row, how, run_id, now, stats, failures, enqueue, allowed, detail_for)
            if kind in ("full", "discover"):
                self._local_inputs(profile, ex, inputs, run_id, now, stats, failures)
            expire_stats = Counter()
            with self.store.connect() as tx:
                expire(tx, profile, run_id, now, expire_stats)
                from .admit import review
                review(tx, profile)
            stats.update(expire_stats)
            stats["elapsed_seconds"] = round(time.monotonic() - t0, 3)
            stats["blocked_or_failed"] = failures[:25]
            conn.execute("UPDATE runs SET finished_at=%s, status='done', stats=%s WHERE id=%s", (self.clock(), J(dict(stats)), run_id))
        out = dict(stats, profile=profile.name, kind=kind, run_id=run_id)
        self.out(self.summary(out))
        return out

    # ---- one fetched page --------------------------------------------------------------
    def _handle(self, conn, profile, ex, it, res, row, how, run_id, now, stats, failures, enqueue, allowed, detail_for=None):
        key, url = it["key"], it["url"]

        def mark(status, detail=None):
            conn.execute("UPDATE queue SET status=%s, detail=%s WHERE run_id=%s AND profile=%s AND url_key=%s",
                         (status, detail, run_id, profile.name, key))
            if it["how"] == "seed":
                conn.execute(
                    "INSERT INTO sources(profile, url_key, url, priority, last_status, last_detail, last_attempt, last_success, failures) "
                    "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (profile, url_key) DO UPDATE SET last_status=EXCLUDED.last_status, "
                    "last_detail=EXCLUDED.last_detail, last_attempt=EXCLUDED.last_attempt, priority=EXCLUDED.priority, "
                    "last_success=COALESCE(EXCLUDED.last_success, sources.last_success), "
                    "failures=CASE WHEN EXCLUDED.last_status='ok' THEN 0 ELSE sources.failures + 1 END",
                    (profile.name, key, url, it["priority"], status, detail, now, now if status == "ok" else None,
                     0 if status == "ok" else 1))

        if how == "reused":
            body, ctype, final, changed = bytes(row["body"]), row["content_type"], row["final_url"], False
            stats["pages_reused"] += 1
        else:
            if res.blocked:
                stats["pages_blocked"] += 1
                failures.append({"url": url, "reason": res.blocked})
                return mark("blocked", res.blocked)
            if res.error or res.status not in (200, 304):
                stats["pages_failed"] += 1
                failures.append({"url": url, "reason": res.error or f"http_{res.status}"})
                return mark("failed", res.error or f"http_{res.status}")
            if res.status == 304:
                if not row or row["body"] is None:
                    stats["pages_failed"] += 1
                    failures.append({"url": url, "reason": "304 without a stored copy"})
                    return mark("failed", "304 without a stored copy")
                body, ctype, final = bytes(row["body"]), row["content_type"], row["final_url"]
                stats["pages_not_modified"] += 1
                conn.execute("UPDATE documents SET checked_at=%s WHERE url_key=%s", (now, key))
            else:
                body, ctype, final = res.body, res.content_type, res.final_url or url
                stats["pages_fetched"] += 1
                if how != "shared" or not row or row["content_hash"] != hashlib.sha256(body).hexdigest():
                    conn.execute(
                        "INSERT INTO documents(url_key, url, final_url, status, content_type, etag, last_modified, content_hash, body, fetched_at, checked_at) "
                        "VALUES (%s,%s,%s,200,%s,%s,%s,%s,%s,%s,%s) ON CONFLICT (url_key) DO UPDATE SET final_url=EXCLUDED.final_url, "
                        "status=200, content_type=EXCLUDED.content_type, etag=EXCLUDED.etag, last_modified=EXCLUDED.last_modified, "
                        "content_hash=EXCLUDED.content_hash, body=EXCLUDED.body, fetched_at=EXCLUDED.fetched_at, checked_at=EXCLUDED.checked_at",
                        (key, url, final, ctype, res.etag, res.last_modified, hashlib.sha256(body).hexdigest(), body, now, now))
                else:
                    conn.execute("UPDATE documents SET checked_at=%s WHERE url_key=%s", (now, key))
        if not any(t in (ctype or "").lower() for t in TEXTUAL) and not body.lstrip()[:1] in (b"<", b"{"):
            stats["pages_unsupported"] += 1      # PDFs, images: no adapter yet
            return mark("unsupported", ctype)
        doc = Doc(url=url, final_url=final or url, content_type=ctype or "", body=body, lead_url=it["lead"])
        mark("ok")
        source = profile.source_for(it["lead"]) or profile.source_for(url)
        if it["how"] == "seed":
            allowed.add(urls.host(doc.final_url))      # a seed that redirects (mlh.io -> www.mlh.com) vouches for where it landed
        if it["how"] == "detail":
            return self._detail(conn, profile, ex, it, doc, source, detail_for, run_id, now, stats, failures)
        if it["how"] != "refresh":
            for ln in links_from(doc, profile, ex, seed_url=it["lead"], allowed=allowed, source=source):
                depth = it["depth"] + (0 if ln.kind == "page" else 1)
                if depth <= profile.discovery["max_depth"]:
                    enqueue(ln.url, it["lead"], it["priority"], depth, "link")
        if "xml" in doc.content_type.lower() and body.lstrip()[:5] in (b"<?xml", b"<rss ", b"<urls", b"<feed"):
            return
        cache_key = hashlib.sha256(json.dumps([doc.content_hash, doc.url_key, profile.name, profile.version, profile.schema.hash,
                                              profile.rules_hash, it["lead"]]).encode()).hexdigest()
        cached = conn.execute("SELECT candidates FROM extractions WHERE cache_key=%s", (cache_key,)).fetchone()
        try:
            if cached:
                from .extract import Candidate
                cands = [Candidate(**c) for c in cached["candidates"]]
            else:
                cands = ex.from_document(doc, source)
                doc_id = conn.execute("SELECT id FROM documents WHERE url_key=%s", (key,)).fetchone()["id"]
                conn.execute("INSERT INTO extractions(cache_key, doc_id, profile, candidates) VALUES (%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                             (cache_key, doc_id, profile.name, J([c.as_json() for c in cands])))
        except Exception as exc:  # noqa: BLE001 - a page that breaks extraction must not stop the run
            stats["extraction_errors"] += 1
            failures.append({"url": url, "reason": f"extraction: {str(exc)[:100]}"})
            return
        stats["candidates"] += len(cands)
        stats["docs_with_candidates" if cands else "docs_without_candidates"] += 1
        self._save(profile, cands, url, key, it["priority"], it["lead"], doc.content_hash, run_id, now, stats, failures)

    def _detail(self, conn, profile, ex, it, doc, source, detail_for, run_id, now, stats, failures):
        """An event's own page: copy only the detail fields it states into the listing's entity."""
        from lxml import html as lhtml
        from .extract import Candidate
        entity_id = (detail_for or {}).get(it["key"])
        if not entity_id:
            stats["details_skipped"] += 1
            return
        try:
            cands = ex.from_document(doc, source)
        except Exception as exc:  # noqa: BLE001
            stats["extraction_errors"] += 1
            failures.append({"url": it["url"], "reason": f"extraction: {str(exc)[:100]}"})
            return
        fields, evidence = {}, {}
        if len(cands) == 1:       # several events on one page: we cannot tell which is ours
            skip = {profile.name_field, "url", profile.expiration.get("field")}     # identity stays with the listing
            fields = {k: v for k, v in cands[0].fields.items() if k not in skip}
            evidence = {k: cands[0].evidence[k] for k in fields if k in cands[0].evidence}
        if "registration_url" in profile.schema.props and "registration_url" not in fields:
            try:
                root = lhtml.fromstring(doc.body.decode("utf-8", "replace"))
                root.make_links_absolute(doc.final_url, handle_failures="ignore")
                for a in root.xpath("//a[@href]"):
                    label = " ".join(a.text_content().split())
                    href = a.get("href", "")
                    if href.startswith("http") and 2 < len(label) <= 40 and REGISTER_LINK.search(label) \
                            and not re.search(r"\b(newsletter|log ?in|sign ?in)\b", label, re.I):
                        fields["registration_url"], evidence["registration_url"] = href, {"raw": label, "method": "regex"}
                        break
            except Exception:  # noqa: BLE001 - a page we cannot parse just has no register link
                pass
        if not fields:
            stats["details_skipped"] += 1
            return
        c = Candidate(fields=fields, evidence=evidence, source_id=f"detail:{it['key']}", url=doc.final_url)
        local = Counter()
        try:
            with self.store.connect() as tx:
                ingest(tx, profile, c, url=doc.final_url, origin=doc.final_url, doc_key=it["key"], priority=it["priority"],
                       lead_url=it["lead"], content_hash=doc.content_hash, run_id=run_id, now=now, stats=local,
                       force_entity=entity_id)
            stats.update({k: v for k, v in local.items() if k in ("observations_new", "observations_updated", "updated_entities")})
            stats["details_enriched"] += 1
        except Exception as exc:  # noqa: BLE001
            stats["ingest_errors"] += 1
            failures.append({"url": it["url"], "reason": f"ingest: {str(exc)[:100]}"})

    def _save(self, profile, cands, url, doc_key, priority, lead, content_hash, run_id, now, stats, failures):
        for c in cands:
            local = Counter()
            try:
                with self.store.connect() as tx:   # one transaction per candidate: a bad record rolls back alone
                    ingest(tx, profile, c, url=url if str(url).startswith("http") else None, origin=str(url), doc_key=doc_key,
                           priority=priority, lead_url=lead, content_hash=content_hash, run_id=run_id, now=now, stats=local)
                stats.update(local)
            except Exception as exc:  # noqa: BLE001
                stats["ingest_errors"] += 1
                failures.append({"url": url, "reason": f"ingest: {str(exc)[:100]}"})

    # ---- saved announcements, e-mails, local documents ---------------------------------------
    def _local_inputs(self, profile, ex, cli_inputs, run_id, now, stats, failures):
        from .saved import load
        base = profile.path.parent if profile.path else Path(".")
        paths = []
        for pattern in list(profile.inputs) + list(cli_inputs):
            p = Path(pattern) if Path(pattern).is_absolute() else base / pattern
            hits = sorted(glob.glob(str(p))) or ([str(p)] if p.exists() else [])
            for h in hits:
                hp = Path(h)
                paths += sorted(x for x in hp.iterdir() if x.is_file()) if hp.is_dir() else [hp]
        for path in paths:
            try:
                leads = list(load(path))
            except Exception as exc:  # noqa: BLE001
                stats["pages_failed"] += 1
                failures.append({"url": str(path), "reason": f"unreadable: {str(exc)[:80]}"})
                continue
            stats["local_documents"] += 1
            for lead in leads:
                source = lead.get("source") or path.name
                where = source if str(source).startswith("http") else path.name
                cands = ex.from_text(where, lead.get("title"), lead.get("text") or "", profile.source_for(source))
                stats["candidates"] += len(cands)
                stats["docs_with_candidates" if cands else "docs_without_candidates"] += 1
                self._save(profile, cands, source, None, 5, None, hashlib.sha256((lead.get("text") or "").encode()).hexdigest(),
                           run_id, now, stats, failures)

    @staticmethod
    def summary(s):
        keys = ["elapsed_seconds", "urls_discovered", "pages_fetched", "pages_not_modified", "pages_reused", "pages_blocked",
                "pages_failed", "docs_with_candidates", "candidates", "new_entities", "updated_entities", "merges",
                "review_cases", "expirations"]
        line = ", ".join(f"{k}={s.get(k, 0)}" for k in keys)
        bad = "".join(f"\n    ! {b['url']}: {b['reason']}" for b in s.get("blocked_or_failed", [])[:10]) if "blocked_or_failed" in s else ""
        return f"[{s['profile']}:{s['kind']}] {line}{bad}"
