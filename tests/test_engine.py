"""Discovery engine acceptance tests, on saved fixtures (no network).

    python -m pytest tests/test_engine.py

They start a private PostgreSQL (or use DISCOVER_TEST_DATABASE_URL). Results here are FIXTURE
results: they prove the engine's behavior, not that any live site currently works.
"""
import json
import re
import threading
from pathlib import Path

import pytest
from engine_support import FIXTURES, FakeClock, FixtureFetcher

from brabble.engine import export, match, urls
from brabble.engine.ingest import decide_review, split_observation
from brabble.engine.profile import ProfileError, build_profile, load_profile
from brabble.engine.run import Engine

ROOT = Path(__file__).resolve().parent.parent
PROFILES = ROOT / "profiles"
S = lambda url, prio=5: {"url": url, "priority": prio}   # noqa: E731

NEON = "Neon Valley Hackathon 2026"


def hack(sources, **over):
    """The real profile. Its count of important fields and the sign-up facts are left out: these pages are sparse
    on purpose, and tests/test_learn.py checks those rules."""
    p = load_profile(PROFILES / "hackathons.yaml", override={"sources": sources, **over})
    p.admission["min_important"] = 0
    p.admission["must_have"] = [f for f in p.admission["must_have"] if not f.startswith("registration_")]
    return p


def jobs(sources, **over):
    return load_profile(PROFILES / "jobs.yaml", override={"sources": sources, **over})


@pytest.fixture
def env(db_url):
    clock, fx = FakeClock(), FixtureFetcher()
    eng = Engine(db_url, fetcher=fx, clock=clock, out=lambda *_: None)
    return type("Env", (), {"url": db_url, "clock": clock, "fx": fx, "eng": eng})


def rows(env, sql, *args):
    with env.eng.store.connect() as c:
        return c.execute(sql, args).fetchall()


def entities(env, profile, **kw):
    kw.setdefault("include_leads", True)
    kw.setdefault("include_expired", True)
    with env.eng.store.connect() as c:
        return export.load_entities(c, profile, **kw)


def by_name(recs, name):
    got = [r for r in recs if r["fields"].get("name") == name or r["fields"].get("title") == name]
    return got


# --- 1. one hackathon announced by independent sources -> one canonical record ------------
def test_two_sources_one_canonical_record_with_both_sources_and_complementary_facts(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2)])
    env.eng.run([p])
    recs = entities(env, p)
    neon = [r for r in recs if "neon-valley-2026" in r["fields"]["url"]]
    assert len(neon) == 1, "organizer page and university page must share one canonical record"
    r = neon[0]
    assert {s["url"] for s in r["sources"]} == {"https://organizer.example/neon-valley-2026",
                                                 "https://uni.example/news/neon-valley"}
    f, prov = r["fields"], r["provenance"]
    assert f["team_size"] == "2-4 members" and prov["team_size"]["source_url"].startswith("https://organizer.example")
    assert f["prize_pool"] == "USD 25000" and prov["prize_pool"]["source_url"].startswith("https://uni.example")
    assert prov["prize_pool"]["original"].startswith("$25,000") and prov["prize_pool"]["method"] == "alias"
    assert prov["prize_pool"]["observed_at"]
    # the organizer is the more authoritative source; the disagreement is kept, not discarded
    assert f["participation_mode"] == "in_person"
    assert prov["participation_mode"]["alternatives"][0]["value"] == "hybrid"
    assert f["registration_deadline"] == "2026-03-20T18:29:00+00:00"      # 23:59 IST, stored in UTC


def test_third_source_without_registration_link_merges_by_fuzzy_match(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2), S("https://news.example/", 3)])
    stats = env.eng.run([p])[0]
    r = [x for x in entities(env, p) if "neon-valley-2026" in x["fields"]["url"]][0]
    assert len(r["sources"]) == 3 and stats["merges"] == 2
    assert [c["detail"]["how"] for c in rows(env, "SELECT detail FROM changes WHERE kind='merged' ORDER BY id")] == ["strong_key", "fuzzy"]


def test_shared_registration_homepage_is_not_an_identity(env):
    p = hack([S("https://platform.example/")])
    env.eng.run([p])
    names = {r["fields"]["name"] for r in entities(env, p)}
    assert names == {"Alpha Coding Challenge 2026", "Beta Buildathon 2026"}      # same registration URL, two listings
    assert match.strong_key_value(p, ["registration_url"], {"registration_url": "https://devfolio.example/"}) is None
    assert match.strong_key_value(p, ["registration_url"], {"registration_url": "https://devfolio.example/e/1?utm_source=x"}) \
        == match.strong_key_value(p, ["registration_url"], {"registration_url": "https://devfolio.example/e/1"})


# --- 2. repeating a run is idempotent; a changed deadline updates and keeps history -------
def test_repeat_run_adds_nothing_and_changed_deadline_updates_and_preserves_old_value(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2)])
    first = env.eng.run([p])[0]
    counts = lambda: (rows(env, "SELECT count(*) n FROM entities")[0]["n"], rows(env, "SELECT count(*) n FROM observations")[0]["n"])  # noqa: E731
    before, parsed_before = counts(), rows(env, "SELECT count(*) n FROM extractions")[0]["n"]
    assert first["new_entities"] > 0

    env.clock.advance(hours=1)
    again = env.eng.run([p])[0]
    assert counts() == before and again["new_entities"] == 0 and again["observations_new"] == 0
    assert again["pages_not_modified"] > 0 and again["pages_fetched"] == 0       # conditional requests, no re-download
    assert rows(env, "SELECT count(*) n FROM extractions")[0]["n"] == parsed_before   # and no re-parsing

    env.clock.advance(hours=1)
    env.fx.edit("https://organizer.example/neon-valley-2026", "March 20, 2026 23:59 IST", "March 25, 2026 23:59 IST")
    changed = env.eng.run([p])[0]
    assert counts() == before and changed["new_entities"] == 0 and changed["updated_entities"] >= 1
    r = [x for x in entities(env, p) if "neon-valley-2026" in x["fields"]["url"]][0]
    assert r["fields"]["registration_deadline"] == "2026-03-25T18:29:00+00:00"
    old = rows(env, "SELECT old, new FROM changes WHERE field='registration_deadline' AND kind='updated'")
    assert [(c["old"], c["new"]) for c in old] == [("2026-03-20T18:29:00+00:00", "2026-03-25T18:29:00+00:00")]


def test_processing_cache_is_keyed_by_profile_version_and_rules(env):
    src = [S("https://organizer.example/city-build-2026", 1)]
    env.eng.run([hack(src)])
    n1 = rows(env, "SELECT count(*) n FROM extractions")[0]["n"]
    env.clock.advance(hours=1)
    env.eng.run([hack(src)])
    assert rows(env, "SELECT count(*) n FROM extractions")[0]["n"] == n1
    env.clock.advance(hours=1)
    env.eng.run([hack(src, version=2)])
    assert rows(env, "SELECT count(*) n FROM extractions")[0]["n"] == 2 * n1


# --- 3. editions and requisitions stay separate ----------------------------------------------
def test_annual_editions_stay_separate_even_when_they_share_a_registration_link(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2)])
    env.eng.run([p])
    recs = entities(env, p)
    e26 = by_name(recs, NEON)[0]
    e25 = by_name(recs, "Neon Valley Hackathon 2025")[0]
    assert e26["id"] != e25["id"]
    assert e25["fields"]["registration_url"] == e26["fields"]["registration_url"]    # the trap: same link both years
    assert e25["fields"]["edition"] == "2025" and e26["fields"]["edition"] == "2026"
    assert len(e25["sources"]) == 1 and e25["status"] == "expired"                    # 2025 ended before the fake "today"


def test_jobs_with_identical_titles_and_distinct_requisitions_stay_separate(env):
    p = jobs([S("https://jobs.example/acme/", 1), S("https://aggregator.example/jobs/", 2)])
    env.eng.run([p])
    recs = entities(env, p)
    be = [r for r in recs if r["fields"]["title"] == "Backend Engineer"]
    ids = sorted((r["fields"]["hiringOrganization"]["name"], r["fields"]["identifier"]["value"]) for r in be)
    assert ids == [("Acme Corp", "REQ-101"), ("Acme Corp", "REQ-102"), ("Globex Inc", "REQ-101")]
    acme101 = next(r for r in be if r["fields"]["identifier"]["value"] == "REQ-101" and r["fields"]["hiringOrganization"]["name"] == "Acme Corp")
    assert len(acme101["sources"]) == 2          # the employer's page and the aggregator's copy: one record
    assert not any("Office Manager" in json.dumps(r["fields"]) for r in recs)   # not relevant, never saved
    assert not any(r["fields"]["title"].startswith("Software Engineer") for r in recs)   # closed on first sight


# --- 4. remote / in-person / hybrid kept; unknowns stay unknown -------------------------------
def test_modes_are_kept_and_missing_facts_stay_unknown(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2), S("https://platform.example/", 3)])
    env.eng.run([p])
    recs = entities(env, p)
    mode = {r["fields"]["name"]: r["fields"].get("participation_mode") for r in recs}
    assert mode["Remote Jam Hackathon 2026"] == "remote"
    assert mode["Open Hybrid Hackathon 2026"] == "hybrid"
    assert mode["City Build Buildathon 2026"] == "in_person"
    lead = by_name(recs, "Midnight Hack")[0]
    assert lead["published"] is False                                   # no start date: retained, not published
    assert "startDate" not in lead["fields"] and "prize_pool" not in lead["fields"] \
        and "participation_mode" not in lead["fields"]                   # "to be announced" is not an amount
    published = entities(env, p, include_leads=False)
    assert "Midnight Hack" not in {r["fields"]["name"] for r in published}
    assert lead["id"] in {r["id"] for r in entities(env, p)}


# --- 5. a second profile alongside, then a third with a custom JSON Schema ---------------------------
def test_jobs_run_alongside_hackathons_with_no_core_change(env):
    h = hack([S("https://organizer.example/", 1)])
    j = jobs([S("https://jobs.example/acme/", 1)])
    stats = env.eng.run([h, j])
    assert {s["profile"] for s in stats} == {"hackathons", "jobs"} and all(s["new_entities"] > 0 for s in stats)
    core = "".join(p.read_text() for p in (ROOT / "src/brabble/engine").glob("*.py"))
    assert not re.search(r"hackathon|hackfest|buildathon|job ?posting|prize|requisition", core, re.I), \
        "the engine core must not mention any category"
    assert {r["profile"] for r in rows(env, "SELECT profile FROM entities")} == {"hackathons", "jobs"}


def test_documents_are_shared_between_profiles_in_one_invocation(env):
    h, j = hack([S("https://aggregator.example/jobs/", 1)]), jobs([S("https://aggregator.example/jobs/", 1)])
    env.eng.run([h, j])
    assert env.fx.calls.count("https://aggregator.example/jobs/") == 1


def test_custom_json_schema_profile_reads_a_saved_announcement(env):
    p = load_profile(PROFILES / "grants.yaml")
    stats = env.eng.run([p])[0]
    assert stats["pages_fetched"] == 0 and stats["new_entities"] == 1 and env.fx.calls == []
    r = entities(env, p, include_leads=False)[0]
    assert r["fields"] == {"title": "Open Source Climate Tools Grant", "funder": "Green Futures Trust",
                           "amount": "USD 50000", "deadline": "2030-06-15",
                           "apply_url": "https://greenfutures.example/apply/climate-tools",
                           "summary": "Funds open-source software that helps communities measure and cut emissions"}
    assert p.schema.source.startswith("file:") and "pattern" in p.schema.json_schema["properties"]["amount"]


def test_custom_schema_requirements_are_enforced(env, tmp_path):
    note = tmp_path / "n.txt"
    note.write_text("Mystery Fund\nFunder: Someone\nAward: $10,000\n")        # no deadline
    p = load_profile(PROFILES / "grants.yaml", override={"inputs": [str(note)]})
    env.eng.run([p])
    assert entities(env, p, include_leads=False) == []
    lead = entities(env, p)[0]
    assert lead["published"] is False and "deadline" not in lead["fields"]


# --- 6. blocked or failing sources never stop the run or expire records ------------------------------------
def test_blocked_and_failing_sources_do_not_stop_others_or_expire_records(env):
    env.fx.fail("https://blocked.example/", "blocked", "http_403")
    env.fx.fail("https://down.example/", "error", "TimeoutError: timed out")
    p = hack([S("https://blocked.example/", 1), S("https://down.example/", 1), S("https://organizer.example/", 2)])
    stats = env.eng.run([p])[0]
    assert stats["pages_blocked"] == 1 and stats["pages_failed"] == 1 and stats["new_entities"] > 0
    assert {b["url"] for b in stats["blocked_or_failed"]} == {"https://blocked.example/", "https://down.example/"}
    st = {r["url"]: r["last_status"] for r in rows(env, "SELECT url, last_status FROM sources")}
    assert st["https://blocked.example/"] == "blocked" and st["https://down.example/"] == "failed"
    assert st["https://organizer.example/"] == "ok"

    live = {r["id"] for r in entities(env, p, include_expired=False)}
    seen = {r["id"]: r["last_seen"] for r in rows(env, "SELECT id, last_seen FROM entities")}
    env.clock.advance(hours=2)                      # now the organizer fails too, everywhere
    env.fx.fail_host("organizer.example", "error", "ConnectionError")
    again = env.eng.run([p])[0]
    assert again["expirations"] == 0 and again["new_entities"] == 0
    assert {r["id"] for r in entities(env, p, include_expired=False)} == live       # nothing expired
    assert {r["id"]: r["last_seen"] for r in rows(env, "SELECT id, last_seen FROM entities")} == seen   # and nothing "seen"


def test_expiration_follows_the_profile_date_and_a_closed_listing_is_noticed_only_on_a_good_fetch(env):
    p = hack([S("https://organizer.example/remote-jam-2026", 1)])
    env.eng.run([p])
    assert entities(env, p, include_expired=False)[0]["status"] == "active"
    env.clock.advance(days=100)                      # past endDate 2026-05-03
    stats = env.eng.run([p])[0]
    assert stats["expirations"] == 1 and entities(env, p, include_expired=False) == []

    q = jobs([S("https://jobs.example/acme/44444444-4444-4444-4444-444444444444", 1)])
    url = "https://jobs.example/acme/44444444-4444-4444-4444-444444444444"
    env.fx.edit(url, '<p class="banner">Position filled</p>', "")
    env.eng.run([q])
    assert entities(env, q, include_expired=False)[0]["status"] == "active"
    env.clock.advance(hours=1)
    env.fx.set(url, env.fx.read(url).decode().replace("</h1>", '</h1><p class="banner">Position filled</p>'))
    env.fx.fail(url, "error", "timeout")             # a failed fetch says nothing...
    assert env.eng.run([q])[0]["expirations"] == 0
    env.fx.clear_failures()                          # ...a good fetch showing "position filled" does
    env.clock.advance(hours=1)
    assert env.eng.run([q])[0]["expirations"] == 1


# --- discovery ----------------------------------------------------------------------------------------
def test_pagination_feeds_and_sitemaps_are_followed_and_irrelevant_links_are_not(env):
    env.eng.run([hack([S("https://organizer.example/", 1)])])
    assert "https://organizer.example/hybrid-hack-2026" in env.fx.calls                 # only reachable via rel=next
    assert "https://organizer.example/past-results" not in env.fx.calls                 # excluded by the profile
    assert "https://organizer.example/about" not in env.fx.calls                        # not relevant

    env.clock.advance(hours=1)       # old copies are stale, so the second engine really asks again
    e2 = Engine(env.url, fetcher=(fx2 := FixtureFetcher()), clock=env.clock, out=lambda *_: None)
    e2.run([hack([S("https://feed.example/rss.xml", 1), S("https://organizer.example/sitemap.xml", 2)])])
    assert "https://organizer.example/remote-jam-2026" in fx2.calls and "https://organizer.example/city-build-2026" in fx2.calls
    # the feed's "Company picnic" is skipped on its title; the sitemap has no keywords in its paths, so all of its
    # entries are tried (within the page budget) and the page without an opportunity simply yields nothing
    assert fx2.calls.count("https://organizer.example/about") == 1
    assert rows(env, "SELECT count(*) n FROM entities WHERE profile='hackathons' AND canonical->>'url' LIKE '%%/about'")[0]["n"] == 0


def test_page_budget_and_redundant_urls(env):
    p = hack([S("https://organizer.example/", 1)])
    stats = env.eng.run([p], budget=3)[0]
    assert len(env.fx.calls) == 3 and stats["pages_fetched"] == 3
    assert len(env.fx.calls) == len(set(urls.url_key(c) for c in env.fx.calls))


# --- review, reversible merges, concurrency, schedule ---------------------------------------------------------
def test_borderline_matches_go_to_review_and_merges_can_be_reversed(env):
    page = lambda title, day: (  # noqa: E731
        '<html><head><title>x</title><script type="application/ld+json">{"@context":"https://schema.org","@type":"Event",'
        f'"name":"{title}","startDate":"2026-08-{day}","organizer":{{"@type":"Organization","name":"Makers Guild"}}}}</script></head>'
        f'<body><main><h1>{title}</h1><p>A hackathon.</p></main></body></html>')
    env.fx.set("https://one.example/a", page("Summer Makers Hackathon", "10"))
    env.fx.set("https://two.example/b", page("Summer Maker Hackathon Weekend", "12"))
    p = hack([S("https://one.example/a", 1), S("https://two.example/b", 2)])
    stats = env.eng.run([p])[0]
    assert stats["new_entities"] == 2 and stats["review_cases"] == 1 and stats["merges"] == 0
    rev = rows(env, "SELECT * FROM reviews WHERE status='open'")[0]
    with env.eng.store.connect() as c:
        decide_review(c, p, rev["id"], "merge", env.clock())
    recs = entities(env, p)
    assert len(recs) == 1 and len(recs[0]["sources"]) == 2
    with env.eng.store.connect() as c:
        obs = c.execute("SELECT id FROM observations WHERE source_id LIKE '%two.example%'").fetchone()["id"]
        split_observation(c, p, obs, env.clock())
    recs = entities(env, p)
    assert len(recs) == 2 and sorted(len(r["sources"]) for r in recs) == [1, 1]
    assert {r["fields"]["name"] for r in recs} == {"Summer Makers Hackathon", "Summer Maker Hackathon Weekend"}
    assert {c["kind"] for c in rows(env, "SELECT kind FROM changes")} >= {"created", "merged", "split"}


def test_concurrent_runs_are_safe(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2), S("https://news.example/", 3)])
    engines = [Engine(env.url, fetcher=FixtureFetcher(), clock=env.clock, out=lambda *_: None) for _ in range(3)]
    results, errs = [], []

    def go(e):
        try:
            results.append(e.run([p])[0])
        except Exception as exc:  # noqa: BLE001
            errs.append(exc)
    ts = [threading.Thread(target=go, args=(e,)) for e in engines]
    [t.start() for t in ts]
    [t.join() for t in ts]
    assert not errs and all(r.get("ingest_errors", 0) == 0 for r in results)
    recs = entities(env, p)
    assert len([r for r in recs if "neon-valley-2026" in r["fields"]["url"]]) == 1
    assert rows(env, "SELECT count(*) n FROM entities WHERE status<>'merged'")[0]["n"] == len(recs)
    assert rows(env, "SELECT count(*) n FROM (SELECT source_id FROM observations GROUP BY source_id HAVING count(*)>1) d")[0]["n"] == 0


def test_schedule_says_what_is_due(env):
    p = hack([S("https://organizer.example/city-build-2026", 1)])      # discover every 6h, refresh every 12h
    assert env.eng.due(p) == ["discover", "refresh"]
    env.eng.run([p])
    assert env.eng.due(p) == []
    env.clock.advance(hours=7)
    assert env.eng.due(p) == ["discover"]
    env.clock.advance(hours=6)
    assert env.eng.due(p) == ["discover", "refresh"]


# --- exports -----------------------------------------------------------------------------------------------------
def test_exports_json_csv_and_icalendar(env):
    p = hack([S("https://organizer.example/", 1), S("https://uni.example/news/", 2)])
    env.eng.run([p])
    with env.eng.store.connect() as c:
        recs = export.load_entities(c, p, history=True)
    assert all(r["published"] for r in recs) and "Midnight Hack" not in export.to_json(recs)
    assert all("history" in r and r["history"][0]["kind"] == "created" for r in recs)
    import csv, io
    table = list(csv.DictReader(io.StringIO(export.to_csv(p, recs))))
    neon = next(r for r in table if r["name"] == NEON)
    assert neon["prize_pool"] == "USD 25000" and "uni.example" in neon["source_urls"] and neon["location"] == "Neon Hall, Bengaluru, IN"
    ics = export.to_ics(recs)
    assert ics.count("BEGIN:VEVENT") == len(recs) and "\r\n" in ics and "\n" not in ics.replace("\r\n", "")
    assert "DTSTART:20260410T033000Z" in ics and "DTEND:20260412T123000Z" in ics     # UTC with Z
    assert "DTSTART;VALUE=DATE:20260501" in ics and "DTEND;VALUE=DATE:20260504" in ics   # whole days: end is exclusive
    assert all(len(line.encode()) <= 75 for line in ics.split("\r\n"))
    lead_recs = export.load_entities(env.eng.store.connect(), p, include_leads=True)
    assert "Midnight" not in export.to_ics(lead_recs)                       # no date, no calendar entry


# --- profile validation, before any network -------------------------------------------------------------------------
def test_invalid_profiles_report_profile_name_and_field_path():
    bad = {"name": "broken", "version": 1,
           "schema": {"vocabulary": "https://schema.org/Event", "extensions": {"mode": {"type": "string"}}, "required": ["name", "nope"]},
           "sources": [{"url": "ftp://x", "priority": "high"}],
           "fields": {"mode": {"parser": "eval", "selectors": ["div["], "regex": "(", "from": ["mode"]},
                      "ghost": {"aliases": ["x"]}},
           "deduplication": {"strong_keys": [["nothing"]], "compare": ["name", "zzz"], "thresholds": {"merge": 0.5, "review": 0.9}},
           "schedule": {"discover_every": "soon"}, "expiration": {"field": "name"}}
    with pytest.raises(ProfileError) as e:
        build_profile(bad)
    msg = str(e.value)
    for needle in ("broken: schema.required: 'nope'", "broken: sources[0].url", "broken: sources[0].priority",
                   "broken: fields.mode.parser: unknown parser 'eval'", "broken: fields.mode.selectors", "broken: fields.mode.regex/map",
                   "broken: fields.mode.from", "broken: fields.ghost: not a property", "broken: deduplication.strong_keys[0]",
                   "broken: deduplication.compare: 'zzz'", "broken: deduplication.thresholds", "broken: schedule.discover_every",
                   "broken: expiration.field: 'name' is not a date property"):
        assert needle in msg, f"missing: {needle}\n{msg}"


def test_custom_schema_must_be_a_valid_json_schema(tmp_path):
    (tmp_path / "s.json").write_text('{"type": "object", "properties": {"x": {"type": "nonsense"}}}')
    with pytest.raises(ProfileError, match=r"bad: schema.json_schema: 's.json' is not a valid JSON Schema"):
        build_profile({"name": "bad", "version": 1, "schema": {"json_schema": "s.json"}}, tmp_path)
    with pytest.raises(ProfileError, match="exactly one of 'vocabulary'"):
        build_profile({"name": "bad", "version": 1, "schema": {}}, tmp_path)
    with pytest.raises(ProfileError, match="not a type in the bundled schema.org mapping"):
        build_profile({"name": "bad", "version": 1, "schema": {"vocabulary": "https://schema.org/Spaceship"}}, tmp_path)


def test_shipped_profiles_validate_and_schema_org_inheritance_works():
    for name in ("hackathons", "jobs", "grants"):
        load_profile(PROFILES / f"{name}.yaml")
    from brabble.engine.profile import Vocabulary, VOCAB_PATH
    v = Vocabulary(json.loads(VOCAB_PATH.read_text()))
    assert {"name", "url", "startDate", "location", "organizer"} <= set(v.properties("EducationEvent"))   # inherited from Thing and Event
    assert "EducationEvent" in v.type_family("Event") and "name" in v.properties("JobPosting")


# --- labeled examples for the thresholds ----------------------------------------------------------------------------------
@pytest.mark.parametrize("name", ["hackathons", "jobs"])
def test_dedup_thresholds_on_labeled_pairs(name):
    pairs = json.loads((FIXTURES / "labeled_pairs.json").read_text())[name]
    p = load_profile(PROFILES / f"{name}.yaml")
    for x in pairs:
        verdict = match.decide(p, x["a"], x["b"])[0]
        assert verdict == x["expect"], f"{x['why']}: got {verdict}"
    res = match.evaluate_pairs(p, pairs)
    assert res["false_merge"] == 0 and res["missed"] == 0, res


# --- the fetcher, without a network --------------------------------------------------------------------------------------------
def test_robots_check_is_off_by_default_and_available_as_a_setting(monkeypatch):
    from brabble.engine.fetch import HttpFetcher
    f = HttpFetcher(min_delay=0, respect_robots=True)
    monkeypatch.setattr(f, "_robots_allows", lambda url: False)
    r = f.fetch("https://example.org/x")
    assert r.blocked == "robots" and r.status == 0
    assert hack([]).crawl["respect_robots"] is False



def test_a_redirecting_seed_vouches_for_the_host_it_lands_on(env):
    """mlh.io redirects to www.mlh.com: links on the landing host still count as the same site."""
    env.fx.redirect("https://old.example/", "https://organizer.example/")
    p = hack([S("https://old.example/", 1)])           # the only host the profile names
    stats = env.eng.run([p])[0]
    assert stats["new_entities"] >= 3
    assert any(c.startswith("https://organizer.example/neon-valley") for c in env.fx.calls)


# --- configuration-only coverage of listing pages that are not plain event pages -------------------------
def shipped_source(profile_name, index, url):
    src = dict(load_profile(PROFILES / f"{profile_name}.yaml").sources[index])
    src["url"] = url
    return src


def test_card_listing_with_source_level_selectors_beats_nameless_structured_data(env):
    """The shape of the MLH events page: Microdata cards with no name, so the shipped source reads the cards."""
    p = hack([shipped_source("hackathons", 0, "https://cards.example/events")])
    stats = env.eng.run([p])[0]
    assert stats["new_entities"] == 2
    got = {r["fields"]["name"]: r["fields"] for r in entities(env, p, include_leads=False)}
    a = got["Card Alpha 2027"]
    assert a["url"] == "https://ext-a.example" and a["startDate"] == "2027-01-08T22:00:00+00:00"
    assert a["participation_mode"] == "in_person" and a["location"] == "Toronto, Ontario"
    assert got["Card Beta 2027"]["participation_mode"] == "remote"


def test_embedded_json_with_a_url_template_and_key_aliases(env):
    """The shape of the Devfolio listing: app state keyed by slug, no URL of its own."""
    p = hack([shipped_source("hackathons", 1, "https://app.example/hackathons")])
    stats = env.eng.run([p])[0]
    got = {r["fields"]["name"]: r["fields"] for r in entities(env, p, include_leads=False)}
    assert set(got) == {"Beta Fest", "Gamma Fest"}                     # the banner object has no dates: not an event
    assert got["Beta Fest"]["url"] == "https://beta-fest.devfolio.co/" and got["Beta Fest"]["participation_mode"] == "remote"
    assert got["Gamma Fest"]["participation_mode"] == "in_person" and got["Gamma Fest"]["endDate"] == "2027-03-02T09:00:00+00:00"
    assert stats["candidates"] == 2


def test_selector_text_plus_regex_numbered_pages_and_source_level_rules(env):
    """The shape of a Greenhouse board: no JSON-LD, employer only in the <title>, pages reached by ?page=N."""
    env.fx.set("https://board.example/acme?page=2", (FIXTURES / "sites/board.example/acme-page-2.html").read_bytes())
    src = shipped_source("jobs", 1, "https://board.example/acme")
    p = jobs([src])
    env.eng.run([p])
    got = {r["fields"]["title"]: r["fields"] for r in entities(env, p, include_leads=False)}
    assert set(got) == {"Software Engineer, Data", "Backend Engineer, API"}      # page 2 was followed; Office Manager was not
    d = got["Software Engineer, Data"]
    assert d["hiringOrganization"] == "Acme" and d["jobLocation"] == "Berlin, DE" and d["identifier"] == "1234567"
    assert "https://board.example/acme/jobs/2222222" not in env.fx.calls


def test_marketing_pages_with_one_loose_fact_are_not_leads(env):
    env.fx.set("https://platform.example/", '<html><body><main><h1>Platform</h1><a href="/promo">Join the hackathon season</a></main></body></html>')
    p = hack([S("https://platform.example/", 1)])
    stats = env.eng.run([p])[0]
    assert stats["new_entities"] == 0 and stats["docs_without_candidates"] >= 1      # one "Hosted by: <a paragraph>" is prose


def test_two_facts_merge_only_when_one_is_a_date_and_field_minimums_hold_back_merges():
    h, j = load_profile(PROFILES / "hackathons.yaml"), load_profile(PROFILES / "jobs.yaml")
    same_day = ({"name": "Techacks 5.0", "startDate": "2027-02-07"}, {"name": "Techacks 5.0", "startDate": "2027-02-07T04:30:00+00:00"})
    assert match.decide(h, *same_day)[0] == "merge"
    no_date = ({"name": "Annual Hackathon", "organizer": "Makers Guild"},) * 2
    assert match.decide(h, *no_date)[0] == "review"
    acme = lambda city: {"title": "Backend Engineer", "hiringOrganization": "Acme Corp", "jobLocation": city}   # noqa: E731
    verdict, score, detail = match.decide(j, acme("Berlin"), acme("Austin"))
    assert verdict == "review" and detail["below_minimum"] == ["jobLocation"] and score > 0.7


def test_source_keys_are_validated():
    with pytest.raises(ProfileError, match=r"sources\[0\]\.(item_selector|colour)"):
        build_profile({"name": "p", "version": 1, "schema": {"vocabulary": "https://schema.org/Event"},
                       "sources": [{"url": "https://x.example/", "item_selector": "a[", "colour": "red"}]})


def test_rdfa_is_read_like_json_ld(env):
    p = hack([S("https://rdfa.example/rally", 1)])
    env.eng.run([p])
    f = entities(env, p, include_leads=False)[0]["fields"]
    assert f["name"] == "RDFa Rally Hackathon 2027" and f["startDate"] == "2027-05-01" and f["participation_mode"] == "remote"
    assert f["organizer"] == {"name": "Rally Org", "@type": "Organization"}
    assert entities(env, p)[0]["provenance"]["startDate"]["method"] == "rdfa"


# --- 7. an event's own page (another host) fills what its listing lacks -------------------------
def test_details_run_fills_gaps_from_the_events_own_page_and_keeps_listing_identity(env):
    env.fx.set("https://listing.example/events", """<html><body>
      <article itemscope itemtype="https://schema.org/Event"><a itemprop="url" href="https://own.example/orbit">
      <span itemprop="name">Orbit Hack 2027</span></a><meta itemprop="startDate" content="2027-03-05T09:00:00+00:00">
      <meta itemprop="endDate" content="2027-03-07T09:00:00+00:00"><span itemprop="location">Pune</span></article></body></html>""")
    env.fx.set("https://own.example/orbit", """<html><head><title>Orbit Hack</title></head><body><h1>Orbit Hack: a different title</h1>
      <p>Prize pool: $5,000</p><p>Team size: 2-4</p><p>Eligibility: students</p>
      <a href="https://own.example/orbit/signup">Register now</a><a href="/login">Log in</a></body></html>""")
    p = hack([S("https://listing.example/events", 1)], discovery={"include": [], "max_pages_per_run": 20, "max_depth": 0})
    env.eng.run([p])
    before = by_name(entities(env, p), "Orbit Hack 2027")[0]["fields"]
    assert "registration_url" not in before and "prize_pool" not in before
    stats = env.eng.run([p], kind="details")[0]
    assert stats["details_queued"] == 1 and stats["details_enriched"] == 1
    after = by_name(entities(env, p), "Orbit Hack 2027")                    # still ONE entity, same name and dates
    assert len(after) == 1 and len(entities(env, p)) == 1
    f = after[0]["fields"]
    assert f["registration_url"] == "https://own.example/orbit/signup"       # a register link, not the login link
    assert f["team_size"] and f["eligibility"] and f["startDate"] == before["startDate"] and f["location"] == "Pune"


def test_the_end_of_a_year_is_not_a_day():
    from brabble.engine import normalize as N
    assert N.date_range("15 Nov 2026 - 17 Jan 2027") == ("2026-11-15", "2027-01-17")
    assert N.date_range("17 December 2026 – 10 January 2027") == ("2026-12-17", "2027-01-10")
    assert N.date_range("10-12 April 2026") == ("2026-04-10", "2026-04-12")
