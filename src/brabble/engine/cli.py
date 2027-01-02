"""`discover` command line.

    discover validate --all
    discover run --profile NAME.yaml              discover run --all
    discover learn --profile NAME URL...          learn how sites serve their lists (no setup per site)
    discover seek --profile NAME [--learn]        find new sites in the links of pages already read
    discover harvest --profile NAME               collect from every learned site, without a browser
    discover crawl --profile NAME                 walk whole sites from their sitemaps and links
    discover sites --profile NAME [--steps]       what was learned, and what could not be read and why
    discover teach --profile NAME --up LINK --down LINK    what belongs and what does not; or --file SHEET.csv
    discover audit --profile NAME                 judge every record again, and show what is held back and why
    discover score --profile NAME                 what each site is worth; --retire/--restore ADDRESS by hand
    discover worker --all                         # scheduled discover/refresh loop
    discover export --profile NAME --format json|csv|ics
    discover review list|decide, discover unmerge, discover evaluate
"""
import argparse
import json
import sys
from pathlib import Path

from .. import ROOT
from . import proxy as proxies
from .profile import ProfileError, load_profile

PROFILES = ROOT / "profiles"


def resolve_profiles(names, all_):
    if all_:
        paths = sorted(PROFILES.glob("*.yaml"))
    else:
        paths = []
        for n in names:
            cands = [Path(n), PROFILES / n, PROFILES / f"{n}.yaml"]
            found = next((c for c in cands if c.is_file()), None)
            if not found:
                sys.exit(f"profile not found: {n} (looked in ., {PROFILES})")
            paths.append(found)
    if not paths:
        sys.exit("no profiles: use --profile NAME or --all")
    out, bad = [], []
    for p in paths:
        try:
            out.append(load_profile(p))
        except ProfileError as e:
            bad.extend(e.problems)
    if bad:
        sys.exit("invalid profile:\n  " + "\n  ".join(bad))
    return out


def main(argv=None):
    ap = argparse.ArgumentParser(prog="discover", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--database", help="a SQLite file, or postgresql://... (default: DISCOVER_DATABASE_URL, else data/orbweaver.db)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def target(p, many=True):
        p.add_argument("--profile", action="append", default=[], help="profile file or name in profiles/")
        if many:
            p.add_argument("--all", action="store_true", help="every profile in profiles/")

    p = sub.add_parser("validate", help="check profiles and schemas without any network request"); target(p)
    p = sub.add_parser("run", help="discover and refresh"); target(p)
    p.add_argument("--kind", choices=["full", "discover", "refresh", "details"], default="full")
    p.add_argument("--input", action="append", default=[], help="saved announcement file or folder to read as well")
    p.add_argument("--budget", type=int, help="override max_pages_per_run")
    p = sub.add_parser("learn", help="learn how sites serve their lists"); target(p, many=False)
    p.add_argument("urls", nargs="*"); p.add_argument("--from-profile", action="store_true", help="every source the profile lists")
    p.add_argument("--file", help="text file with one address per line"); p.add_argument("--again", action="store_true", help="relearn known sites")
    p.add_argument("--unread", action="store_true", help="try again every site that was empty or failed")
    p.add_argument("--workers", type=int, default=4, help="sites learned side by side, one browser each")
    p.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("seek", help="find sites nobody listed"); target(p, many=False)
    p.add_argument("--limit", type=int, default=30); p.add_argument("--learn", action="store_true", help="learn them right away")
    p.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("harvest", help="collect from every learned site"); target(p, many=False)
    p.add_argument("--only", action="append", help="only sites whose address contains this"); p.add_argument("--max-pages", type=int, default=120)
    p.add_argument("--signup-minutes", type=float, default=25, help="time for sign-up pages; the rest wait for the next run")
    p.add_argument("--new", type=int, metavar="N", help="stop after about N new records worth listing (0: all; default: the profile's crawl.aim)")
    p.add_argument("--reread", action="store_true", help="read every record again, also those that did not change")
    p.add_argument("--details", type=int, default=1500, help="records per site to read in full"); p.add_argument("--no-browser", action="store_true")
    p.add_argument("--workers", type=int, default=32, help="websites read side by side (each one request at a time)")
    p = sub.add_parser("crawl", help="walk whole sites, page by page, from their sitemaps and links"); target(p, many=False)
    p.add_argument("--only", action="append", help="only sites whose address contains this"); p.add_argument("--pages", type=int, default=150, help="pages per site and run")
    p.add_argument("--workers", type=int, default=32, help="sites walked side by side (each one request at a time)"); p.add_argument("--no-browser", action="store_true")
    p = sub.add_parser("enrich", help="read each listed record's own page for what only it states: picture, tickets, speakers, map point"); target(p, many=False)
    p.add_argument("--missing", help="only records lacking one of these fields, separated by commas (default: any stated field or the map point)")
    p.add_argument("--workers", type=int, default=16, help="pages read side by side (one at a time per website)")
    p.add_argument("--minutes", type=float, help="stop after this long; the rest is read first next time")
    p.add_argument("--limit", type=int, help="read at most this many pages")
    p = sub.add_parser("sites", help="learned sites and their state"); target(p, many=False); p.add_argument("--steps", action="store_true")
    p = sub.add_parser("audit", help="what is kept out of the directory, and why"); target(p, many=False)
    p = sub.add_parser("teach", help="thumbs up or down on records: the filter learns from it"); target(p, many=False)
    p.add_argument("--up", action="append", default=[], metavar="LINK", help="this one belongs")
    p.add_argument("--down", action="append", default=[], metavar="LINK", help="this one does not")
    p.add_argument("--file", help="a sheet (csv) with an 'Event link' and a 'Vote' column: up or down")
    p = sub.add_parser("coverage", help="per site: records held, listed, and how many carry each important fact"); target(p, many=False)
    p.add_argument("--only", action="append", help="only sites whose address contains this")
    p = sub.add_parser("score", help="what each site is worth over time"); target(p, many=False)
    p.add_argument("--restore", action="append", default=[], metavar="ADDRESS"); p.add_argument("--retire", action="append", default=[], metavar="ADDRESS")
    p = sub.add_parser("worker", help="run discover/refresh on each profile's schedule"); target(p)
    p.add_argument("--tick", type=int, default=60); p.add_argument("--once", action="store_true")
    p = sub.add_parser("export", help="canonical records as json, csv or ics"); target(p, many=False)
    p.add_argument("--format", choices=["json", "csv", "ics"], default="json")
    p.add_argument("--out"); p.add_argument("--include-leads", action="store_true")
    p.add_argument("--include-expired", action="store_true"); p.add_argument("--history", action="store_true")
    p = sub.add_parser("review", help="borderline matches"); target(p, many=False)
    p.add_argument("action", choices=["list", "decide"]); p.add_argument("id", nargs="?", type=int)
    p.add_argument("decision", nargs="?", choices=["merge", "separate"])
    p = sub.add_parser("unmerge", help="move one observation back to an entity of its own"); target(p, many=False)
    p.add_argument("observation", type=int)
    p = sub.add_parser("evaluate", help="score labeled pairs at the profile's thresholds"); target(p, many=False)
    p.add_argument("pairs", help="JSON file: [{a: fields, b: fields, same: bool}]")
    for name in ("learn", "harvest", "seek", "crawl"):
        sub.choices[name].add_argument("--browsers", type=int, help="browsers open at once (default: DISCOVER_BROWSERS, else up to 3)")
    for name in ("run", "learn", "harvest", "seek", "crawl", "worker", "audit", "teach"):
        proxies.options(sub.choices[name])
    args = ap.parse_args(argv)

    profiles = resolve_profiles(args.profile, getattr(args, "all", False))
    try:
        for pr in profiles:                    # said on the command line: before what the profile says
            for key in ("proxy", "no_proxy"):
                if getattr(args, key, None) is not None:
                    proxies.sound(args.proxy)
                    setattr(pr, key, getattr(args, key))
        return _run(args, profiles)
    except proxies.ProxyError as e:
        sys.exit(str(e))


def _run(args, profiles):
    if args.cmd == "validate":
        for pr in profiles:
            print(f"ok  {pr.name} v{pr.version}  schema={pr.schema.source}  fields={len(pr.schema.props)}  sources={len(pr.sources)}")
        return 0
    if args.cmd == "evaluate":
        from .match import evaluate_pairs
        data = json.loads(Path(args.pairs).read_text())
        pairs = data[profiles[0].name] if isinstance(data, dict) else data      # {profile: [pairs]} or a plain list
        print(json.dumps(evaluate_pairs(profiles[0], pairs), indent=2))
        return 0

    from .run import Engine
    from .runs import Busy
    from .store import where
    engine = Engine(where(args.database, ROOT / "data"))
    if args.cmd == "run":
        engine.run(profiles, kind=args.kind, inputs=args.input, budget=args.budget)
    elif args.cmd in ("learn", "harvest", "seek", "crawl"):
        from .crawler import Crawler
        from .sites import Sites
        with Crawler.for_profile(profiles[0], not args.no_browser, args.browsers) as web:
            s = Sites(engine.store, web, out=lambda m: print(m, flush=True), renderer=web.renderer)
            if args.cmd == "harvest":
                try:
                    s.harvest(profiles[0], args.only, args.max_pages, args.details, workers=args.workers, signup_minutes=args.signup_minutes,
                              aim=args.new, reread=args.reread)
                except Busy as e:
                    sys.exit(str(e))
            elif args.cmd == "crawl":
                s.crawl(profiles[0], args.only, args.pages, args.workers)
            elif args.cmd == "seek":
                found = s.seek(profiles[0], args.limit)
                print("\n".join(f"{u[:80]:80} {why}" for u, why in found))
                if args.learn:
                    print(dict(s.learn(profiles[0], [u for u, _ in found])))
            else:
                todo = list(args.urls) + ([x["url"] for x in profiles[0].sources] if args.from_profile else [])
                todo += [ln.split()[0] for ln in Path(args.file).read_text().splitlines() if ln.strip() and not ln.startswith("#")] if args.file else []
                if args.unread:
                    with engine.store.connect() as conn:
                        todo += [r["url"] for r in conn.execute("SELECT url FROM site_plans WHERE profile=%s AND status IN ('empty','failed','drifted')", (profiles[0].name,))]
                print(dict(s.learn(profiles[0], todo, args.again or args.unread, args.workers, rest=None if args.urls or args.file else "7d")))
            print("  " + ", ".join(f"{k}={v}" for k, v in web.stats.items()))
        engine.store.close()
    elif args.cmd == "enrich":
        from .crawler import Crawler
        from .enrich import enrich
        with Crawler.for_profile(profiles[0], False) as web:      # markup is in the page as sent: no browser, little memory
            enrich(engine.store, profiles[0], web, missing=args.missing.split(",") if args.missing else None, workers=args.workers,
                   minutes=args.minutes, limit=args.limit, out=lambda m: print(m, flush=True))
        engine.store.close()
    elif args.cmd == "sites":
        with engine.store.connect() as conn:
            for r in conn.execute("SELECT * FROM site_plans WHERE profile=%s ORDER BY status, url", (profiles[0].name,)):
                plans = (r["plan"] or {}).get("plans") or []
                how = "; ".join(f"{p['access']} {'paged' if p['paging'] else 'one page'}" for p in plans)
                print(f"{r['status']:8} {r['url'][:70]:70} {'; '.join(x for x in (how, r['reason']) if x)}  {(r['stats'] or {}).get('kept', '')}")
                if args.steps:
                    print("".join(f"           {x}\n" for x in r["steps"]), end="")
    elif args.cmd == "audit":
        from . import admit
        with engine.store.connect() as conn:
            n = admit.review(conn, profiles[0])
            print(f"listed {n['listed']}, held back {n['held']} (trimmed now: {n['trimmed']}, let in now: {n['let_in']})")
            for why, many, names in admit.report(conn, profiles[0]):
                print(f"{many:5}  {why}\n         e.g. " + "; ".join(x[:45] for x in names))
    elif args.cmd == "teach":
        from . import admit, kinds
        pr = profiles[0]
        if not kinds.of(pr):
            sys.exit(f"{pr.name} does not sort by kind")
        said = {**(kinds.votes(args.file) if args.file else {}), **dict.fromkeys(args.up, True), **dict.fromkeys(args.down, False)}
        with engine.store.connect() as conn:
            found = {r["url"]: r["canonical"] for r in conn.execute("SELECT canonical->>'url' AS url, canonical FROM entities WHERE profile=%s AND status<>'merged' "
                                                                    "AND canonical->>'url' = ANY(%s)", (pr.name, list(said)))}
            n = kinds.teach(pr, [(found[u], w) for u, w in said.items() if u in found])
            print(f"learned from {n} votes" + "".join(f"\n  not found: {u}" for u in said if u not in found))
            if n:
                r = admit.review(conn, pr)
                print(f"judged again: {r['let_in']} let in, {r['trimmed']} taken out, {r['listed']} listed")
    elif args.cmd == "coverage":
        from . import coverage
        with engine.store.connect() as conn:
            print(coverage.report(conn, profiles[0], args.only))
    elif args.cmd == "score":
        from datetime import datetime, timezone
        from . import score, urls
        now, pr = datetime.now(timezone.utc), profiles[0]
        with engine.store.connect() as conn:
            for u in args.retire:
                score.retire(conn, pr, urls.url_key(u), "retired by hand", now)
            for u in args.restore:
                score.restore(conn, pr, urls.url_key(u), now)
            print(f"{'score':>5} {'own':>5} {'live':>5} {'new/mo':>6} {'runs':>4}  address")
            for r in score.table(conn, pr, now):
                if r["score"] is None:
                    print(f"{'-':>5} {'':>5} {'':>5} {'':>6} {0:>4}  {r['url']}")
                else:
                    new = "?" if r["new_30d"] is None else f"{r['new_30d']:g}"
                    print(f"{r['score']:5.0f} {r['only_here']:5g} {r['live']:5g} {new:>6} {r['harvests']:4}  {r['url']}"
                          + (f"   [retired: {r['reason']}]" if r["status"] == "retired" else ""))
    elif args.cmd == "worker":
        from .crawler import Crawler
        from .sites import Sites

        def harvest(p):
            with Crawler.for_profile(p) as web:
                s = Sites(engine.store, web, out=lambda m: print(m, flush=True), renderer=web.renderer)
                if s.due(p):
                    s.harvest(p)
                    s.crawl(p)
        engine.worker(profiles, tick=args.tick, once=args.once, also=harvest)
    elif args.cmd == "export":
        from . import export
        with engine.store.connect() as conn:
            recs = export.load_entities(conn, profiles[0], args.include_leads, args.include_expired, args.history)
        text = {"json": export.to_json, "csv": lambda r: export.to_csv(profiles[0], r),
                "ics": export.to_ics}[args.format](recs)
        Path(args.out).write_text(text, encoding="utf-8") if args.out else sys.stdout.write(text)
    elif args.cmd == "review":
        from .ingest import decide_review
        with engine.store.connect() as conn:
            if args.action == "list":
                for r in conn.execute("SELECT r.id, r.score, r.detail, a.fields AS new, e.canonical AS other FROM reviews r "
                                      "JOIN observations a ON a.id=r.observation_id JOIN entities e ON e.id=r.entity_id "
                                      "WHERE r.profile=%s AND r.status='open' ORDER BY r.id", (profiles[0].name,)):
                    nf = profiles[0].name_field
                    print(f"#{r['id']} score={r['score']:.2f} {r['new'].get(nf)!r} ~ {r['other'].get(nf)!r} {r['detail']}")
            else:
                from datetime import datetime, timezone
                decide_review(conn, profiles[0], args.id, args.decision, datetime.now(timezone.utc))
    elif args.cmd == "unmerge":
        from datetime import datetime, timezone
        from .ingest import split_observation
        with engine.store.connect() as conn:
            print("new entity", split_observation(conn, profiles[0], args.observation, datetime.now(timezone.utc)))
    return 0


if __name__ == "__main__":
    sys.exit(main())
