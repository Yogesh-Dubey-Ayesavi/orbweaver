"""Learning a site from a bare address, against a local web server (no internet).

    python -m pytest tests/test_learn.py

The server hosts made-up sites that each serve their list differently: a script-built page with a paged data
call, a POST call with an offset, a cursor, plain HTML pages. Field names are deliberately unlike each other.
"""
import json
import threading
import time
from collections import Counter
from datetime import datetime, timedelta, timezone
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qsl, urlsplit

import pytest

from brabble.engine import records as R
from brabble.engine.fetch import HttpFetcher
from brabble.engine.learn import Harvest, Learner, next_request, url_template
from brabble.engine import admit, match, score
from brabble.engine.profile import ProfileError, load_profile
from brabble.engine.sites import Sites
from brabble.engine.store import Store

ROOT = Path(__file__).resolve().parent.parent
NOW = datetime.now(timezone.utc).replace(microsecond=0)
day = lambda n: (NOW + timedelta(days=n)).isoformat()   # noqa: E731


def events(n, start=10):
    return [{"uid": f"evt-{i:03}", "headline": {"title": f"Orbit Hackathon {i:03}"}, "opensAt": day(start + i), "closesAt": day(start + i + 2),
             "regEndsAt": day(start + i - 3), "minTeam": 2, "maxTeam": 4, "isOnline": i % 2 == 0,
             "award": {"amount": 1000 + i, "currency": "USD"}, "createdAt": day(-50)} for i in range(n)]


class World:
    """What the server serves. Tests change it to play a redesign."""
    def __init__(self):
        self.events, self.key, self.hits = events(25), "results", []


def handler(w):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def send(self, body, ctype="text/html", status=200):
            b = body.encode() if isinstance(body, str) else json.dumps(body).encode()
            self.send_response(status)
            self.send_header("Content-Type", ctype if isinstance(body, str) else "application/json")
            self.send_header("Content-Length", str(len(b)))
            self.end_headers()
            self.wfile.write(b)

        def do_GET(self):
            p = urlsplit(self.path)
            q = dict(parse_qsl(p.query))
            w.hits.append((self.path, self.headers.get("User-Agent", "")))
            if p.path == "/app/hackathons":        # an empty shell; a script fetches and draws the list
                return self.send("""<html><head><title>Open hackathons</title></head><body><div id=list></div><button id=m>Load more</button>
                  <script>let n=1; async function go(){let r=await fetch('/api/search?kind=open&pageNo='+n+'&size=10'); let d=await r.json();
                  for (const e of (d.results||d.items||[])) list.insertAdjacentHTML('beforeend',
                    `<a class=card href="/app/hackathons/${e.uid}"><h3>${(e.headline||e).title}</h3></a>`); n++;} m.onclick=go; go();</script></body></html>""")
            if p.path == "/api/search":
                i = (int(q.get("pageNo", 1)) - 1) * int(q.get("size", 10))
                return self.send({"meta": {"total": len(w.events)}, w.key: w.events[i:i + int(q.get("size", 10))]})
            if p.path.startswith("/app/hackathons/"):
                uid = p.path.rsplit("/", 1)[-1]
                return self.send(f"<html><body><div id=x></div><script>fetch('/api/item/{uid}').then(r=>r.json()).then(d=>x.innerText=d.item.title)</script></body></html>")
            if p.path.startswith("/api/item/"):
                e = next(e for e in w.events if e["uid"] == p.path.rsplit("/", 1)[-1])
                return self.send({"item": {"uid": e["uid"], "title": e["headline"]["title"], "venueCity": "Pune", "whoCanApply": "Students over 18",
                                           "organiserName": f"Club {e['uid']}", "a": 1, "b": 2, "c": 3, "d": 4}})
            if p.path.startswith("/plain"):        # ordinary pages: /plain/hackathons, /plain/hackathons/page/2/
                n = int(p.path.rstrip("/").rsplit("/", 1)[-1]) if "/page/" in p.path else 1
                rows = "".join(f"<li class=ev><a href='/plain/e/{e['uid']}'><h3>{e['headline']['title']}</h3></a><span>Starts</span><b>{e['opensAt'][:10]}</b></li>"
                               for e in w.events[(n - 1) * 10:n * 10])
                return self.send(f"<html><title>Hackathons</title><body><ul>{rows}</ul><a href='/plain/hackathons/page/2/'>2</a></body></html>")
            if p.path == "/mixed/events":          # a general list: only some records are on topic
                rows = [{"name": n, "url": f"/mixed/{i}", "start": day(5 + i)} for i, n in enumerate(
                    ["City Hackathon", "Jazz Night", "Wine Tasting", "AI Hackfest", "Book Club", "Hackathon Masterclass Hiring Day"])]
                return self.send(f"<html><title>Events in town</title><script type='application/json'>{json.dumps({'ev': rows})}</script></html>")
            if p.path == "/two/hackathons":        # one address asked two questions: a few picked records, then everything
                return self.send("""<html><head><title>Hackathons</title></head><body><div id=list></div><script>(async()=>{
                  for (const u of ['/api/two?featured=1','/api/two?sort=new']) { let d=await (await fetch(u)).json();
                  for (const e of d.results) list.insertAdjacentHTML('beforeend', `<a href="/two/${e.uid}">${e.headline.title}</a>`);} })()</script></body></html>""")
            if p.path == "/api/two":
                return self.send({"results": w.events[:3] if "featured" in q else w.events})
            if p.path == "/search/hackathon":      # a search that pads its results once the real ones run out
                n = int(q.get("page", 1))
                names = [f"Delta Hackathon {i}" for i in range(6)] if n == 1 else ["Harbour Jam"] + [f"Cooking Class {n}-{i}" for i in range(5)] if n < 30 else []
                rows = [{"name": x, "url": f"/ev/{x.replace(' ', '_')}", "start": day(9)} for x in names]
                return self.send(f"<html><title>Hackathon events near you</title><script type='application/json'>{json.dumps({'ev': rows})}</script><a href='?page=2'>2</a></html>")
            if p.path.startswith("/ev/"):
                t = "Harbour Jam, a weekend hackathon" if "Harbour" in p.path else "Cooking Class"
                return self.send(f"<html><title>{t}</title><body><h1>{t}</h1><p>Come along.</p></body></html>")
            if p.path in ("/keyed/hackathons", "/signed/hackathons"):
                return self.send("""<html><head><title>Hackathons</title></head><body><div id=list></div><script>
                  fetch('/api/keyed?kind=all', {headers: {apikey: 's3cret'}}).then(r=>r.json()).then(d=>{ for (const e of d.results)
                  list.insertAdjacentHTML('beforeend', `<a href="/keyed/${e.uid}">${e.headline.title}</a>`); })</script></body></html>""".replace("/api/keyed", "/api/signed" if "signed" in p.path else "/api/keyed"))
            if p.path in ("/api/keyed", "/api/signed"):         # the second answers anyone; its page sends a key all the same
                ok = self.headers.get("apikey") == "s3cret" or p.path == "/api/signed"
                return self.send({"results": w.events} if ok else {"error": "no key"}, status=200 if ok else 401)
            if p.path == "/town/list":             # no dates on the list, and the page never says what it is about
                names = ["River Hackathon", "Jazz Night", "Port Hackathon", "Wine Tasting", "Hill Hackathon", "Book Club"]
                return self.send("<html><title>What is on</title><body><div>" + "".join(
                    f"<div class=c><a href='/town/{i}'><h3>{n}</h3></a><p>Read all about it here</p></div>" for i, n in enumerate(names)) + "</div></body></html>")
            if p.path.startswith("/town/"):
                return self.send(f"<html><body><h1>Event</h1><p>Start date: {day(int(p.path[-1]) + 4)[:10]}</p></body></html>")
            if p.path == "/late/hackathons":       # goes quiet, then asks for its list, which is slow to come; links to a sister list
                return self.send("""<html><head><title>Hackathons</title></head><body><a href="/plain/hackathons">All hackathons</a><div id=list></div><script>
                  setTimeout(()=>fetch('/api/late?kind=late').then(r=>r.json()).then(d=>{ for (const e of d.results)
                  list.insertAdjacentHTML('beforeend', `<a href="/late/${e.uid}">${e.headline.title}</a>`); }), 3000)</script></body></html>""")
            if p.path == "/api/late":
                time.sleep(4)
                return self.send({"results": w.events})
            if p.path == "/bare/hackathons":       # no list of its own, only a link to another one
                return self.send("<html><title>Hackathons</title><body><a href='/plain/hackathons'>All hackathons</a></body></html>")
            if p.path == "/wall/hackathons":
                return self.send("<html><title>Just a moment...</title>Just a moment...</html>", status=403)
            return self.send("<html><body>nothing here</body></html>", status=200 if p.path == "/" else 404)
    return H


@pytest.fixture
def web():
    w = World()
    srv = ThreadingHTTPServer(("127.0.0.1", 0), handler(w))
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    w.base = f"http://127.0.0.1:{srv.server_port}"
    yield w
    srv.shutdown()


@pytest.fixture(scope="module")
def browser():
    pytest.importorskip("playwright")
    from brabble.engine.render import Renderer, browser_path
    if not browser_path():
        pytest.skip("no Chromium installed")
    with Renderer("TestBot") as r:
        yield r


@pytest.fixture
def profile():
    return load_profile(ROOT / "profiles" / "hackathons.yaml")


@pytest.fixture
def fetcher():
    return HttpFetcher(min_delay=0, retries=0, name="TestBot")


def test_columns_are_understood_under_any_names(profile):
    sem = R.Semantics(profile)
    shapes = {
        "a": [{"title": f"Alpha {i}", "submission_period_dates": "Oct 27 - Dec 22, 2026", "prize_amount": f"$<b>{i + 1},000</b>",
               "organization_name": "Org", "url": f"https://a.example/{i}", "thumbnail_url": f"https://a.example/{i}.png"} for i in range(5)],
        "b": [{"_source": {"name": f"Beta {i}", "starts_at": day(i), "ends_at": day(i + 1), "team_min": 1, "team_size": 4, "is_online": True,
               "setting": {"reg_ends_at": day(i - 1), "reg_starts_at": day(-9)}}, "_id": i, "x": 1} for i in range(5)],
        "c": [{"name": f"Gamma {i}", "start": 1900000000000 + i, "end": 1900009000000 + i, "website": f"https://c{i}.example", "virtual": i == 0,
               "hybrid": i == 1, "createdAt": day(-3)} for i in range(5)],
    }
    got = {}
    for k, items in shapes.items():
        rows = R.json_record_sets({"list": items})[0].rows
        m = R.match_columns(rows, sem)
        for prop, cols in R.enum_columns(rows, sem).items():
            m.setdefault(prop, {"col": cols[0], "score": 1, "transform": None})["also"] = cols
        got[k] = [R.read_row(r, m, sem, None)[0] for r in rows]
    a, b, c = got["a"][0], got["b"][0], got["c"]
    assert (a["startDate"], a["endDate"], a["prize_pool"], a["url"], a["organizer"]) == ("2026-10-27", "2026-12-22", "USD 1000", "https://a.example/0", "Org")
    assert b["team_size"] == "1-4" and b["participation_mode"] == "remote"
    assert datetime.fromisoformat(b["registration_deadline"]) == datetime.fromisoformat(day(-1))      # when it ends, not when it starts
    assert [x.get("participation_mode") for x in c[:3]] == ["remote", "hybrid", None]                    # all flags false: unknown, not guessed
    assert c[0]["startDate"].startswith("2030-") and "registration_deadline" not in c[0]


def test_link_pattern_needs_agreement_and_an_identifying_column():
    rows = [{"slug": f"ev-{i}", "host": "Acme"} for i in range(4)]
    assert url_template(rows, {f"https://ev-{i}.x.example/go" for i in range(3)} | {"https://www.Acme.com/"}) == "https://{slug}.x.example/go"
    assert url_template(rows, {"https://ev-1.x.example/"}) is None


def test_script_built_site_is_learned_paged_and_read_without_the_browser(web, browser, profile, fetcher):
    got = Learner(profile, fetcher, browser).learn(web.base + "/app/hackathons")
    assert got["status"] == "learned", got["steps"]
    plan = got["plans"][0]
    assert plan["access"] == "api" and (plan["paging"]["key"], plan["paging"]["step"]) == ("pageNo", 1)
    assert plan["columns"]["url"]["transform"] == f"template:{web.base}/app/hackathons/{{uid}}"
    assert plan["detail"]["access"] == "api" and plan["detail"]["request"]["url"].endswith("/api/item/{uid}")
    web.hits.clear()
    h = Harvest(profile, fetcher)
    recs, stats = h.listing(plan)
    assert len(recs) == 25 and stats["pages"] <= 4                                     # 3 pages, then one that brings nothing new
    f, _, row = recs[0]
    assert f["prize_pool"] == "USD 1000" and f["registration_deadline"] and f["participation_mode"] == "remote"
    extra, _, _ = h.detail(plan, f, row)
    assert extra["location"] == "Pune" and "Students" in extra["eligibility"]
    assert all("/api/" in u for u, _ in web.hits) and all(ua.startswith("TestBot/") for _, ua in web.hits)      # data calls only, own name


def test_a_list_asked_for_late_is_waited_for(web, browser):
    v = browser.visit(web.base + "/late/hackathons", interact=False)
    assert [len(c.data["results"]) for c in v.calls if "/api/late" in c.url] == [25]


def test_a_data_request_that_is_dropped_once_is_asked_again(web, monkeypatch):
    f = HttpFetcher(min_delay=0, retries=1, name="TestBot")
    s, n = f._session(), []
    real = s.request

    def flaky(*a, **k):
        n.append(1)
        if len(n) == 1:
            raise ConnectionError("dropped")
        return real(*a, **k)
    monkeypatch.setattr(s, "request", flaky)
    monkeypatch.setattr("brabble.engine.fetch.time.sleep", lambda _: None)
    assert f.request("GET", web.base + "/api/search?pageNo=1").ok and len(n) == 2


def test_a_refusal_dressed_as_a_good_answer_is_waited_out(monkeypatch):
    from types import SimpleNamespace as NS

    from brabble.engine import fetch
    clock, no = [1000.0], b'{"data":{"status":false,"status_code":429,"msg":"You have exceeded the request limit, will reset after 26 seconds"}}'
    monkeypatch.setattr(fetch, "time", NS(monotonic=lambda: clock[0], sleep=lambda s: clock.__setitem__(0, clock[0] + s)))
    answers = [NS(status_code=200, content=no, headers={"cache-control": "max-age=300, public", "age": "260"}, url="u"),
               NS(status_code=200, content=b'{"data": [1]}', headers={}, url="u")]
    f = HttpFetcher(min_delay=0, retries=1, name="TestBot")
    monkeypatch.setattr(f, "_session", lambda: NS(request=lambda *a, **k: answers.pop(0)))
    for _ in range(100):
        f.limiter.wait("x.org", "/api")
    r = f.request("GET", "https://x.org/api")
    assert r.ok and r.body == b'{"data": [1]}' and clock[0] - 1000 >= 40            # not before the cached refusal is gone
    assert 0.7 < f.limiter._pace["x.org", "/api"] < 0.8                                      # 101 a minute was too much: 80 from now on
    answers[:] = [NS(status_code=200, content=no, headers={}, url="u")] * 2
    assert not f.request("GET", "https://x.org/api").ok                              # never taken for an empty list


def test_told_to_stay_it_does_not_look_for_a_list_elsewhere(web, profile, fetcher):
    eyes = Learner(profile, fetcher, None)
    eyes.stay = True
    assert eyes.learn(web.base + "/bare/hackathons")["status"] == "empty"


def test_a_list_that_is_a_source_of_its_own_never_stands_in_for_another(web, profile, fetcher):
    assert Learner(profile, fetcher, None).learn(web.base + "/bare/hackathons")["status"] == "learned"
    profile.sources = [*profile.sources, {"url": web.base + "/plain/hackathons"}]
    assert Learner(profile, fetcher, None).learn(web.base + "/bare/hackathons")["status"] == "empty"


def test_with_no_set_subject_every_record_speaks_for_itself(web, fetcher):
    any_event = load_profile(ROOT / "profiles" / "competitions.yaml")
    assert Learner(any_event, fetcher, None).signs({"name": "Jazz Night"}, {})


def test_plain_pages_are_learned_without_a_browser(web, profile, fetcher):
    got = Learner(profile, fetcher, None).learn(web.base + "/plain/hackathons")
    plan = got["plans"][0]
    assert plan["access"] == "html" and plan["paging"]["type"] == "path"
    recs, _ = Harvest(profile, fetcher).listing(plan)
    assert len(recs) == 25 and all(f["startDate"] for f, _, _ in recs)


def test_general_list_keeps_only_records_that_are_about_the_subject(web, profile, fetcher):
    plan = Learner(profile, fetcher, None).learn(web.base + "/mixed/events")["plans"][0]
    names = {f["name"] for f, _, _ in Harvest(profile, fetcher).listing(plan)[0]}
    assert {"City Hackathon", "AI Hackfest"} <= names and not names & {"Jazz Night", "Wine Tasting", "Book Club"}


def test_past_records_are_not_collected(web, profile, fetcher):
    web.events = events(8, start=-40)
    for e, late in zip(web.events[5:], events(3, start=20)):
        e.update(opensAt=late["opensAt"], closesAt=late["closesAt"])
    plan = Learner(profile, fetcher, None).learn(web.base + "/plain/hackathons")["plans"][0]
    assert len(Harvest(profile, fetcher).listing(plan)[0]) == 3


def test_a_block_page_is_reported_not_worked_around(web, profile, fetcher):
    got = Learner(profile, fetcher, None).learn(web.base + "/wall/hackathons")
    assert got["status"] == "blocked" and len([u for u, _ in web.hits if u.startswith("/wall")]) == 1


def test_a_site_with_nothing_upcoming_is_kept_and_picks_up_the_next_announcement(web, profile, fetcher):
    web.events = events(8, start=-40)
    got = Learner(profile, fetcher, None).learn(web.base + "/plain/hackathons")
    assert got["status"] == "learned" and "nothing upcoming today: 8 records" in got["reason"]
    h = Harvest(profile, fetcher)
    recs, stats = h.listing(got["plans"][0])
    assert recs == [] and h.drifted(got["plans"][0], recs, stats) is None                 # quiet, not broken
    web.events = events(2, start=20) + web.events
    assert len(h.listing(got["plans"][0])[0]) == 2


def test_the_fuller_of_two_answers_from_one_address_is_used(web, browser, profile, fetcher):
    plan = Learner(profile, fetcher, browser).learn(web.base + "/two/hackathons")["plans"][0]
    assert "sort=new" in plan["request"]["url"] and len(Harvest(profile, fetcher).listing(plan)[0]) == 25


def test_undated_general_list_keeps_records_that_name_the_subject(web, profile, fetcher):
    plan = Learner(profile, fetcher, None).learn(web.base + "/town/list")["plans"][0]
    assert plan["undated"] and not plan["topical"]
    assert {f["name"] for f, _, _ in Harvest(profile, fetcher).listing(plan)[0]} == {"River Hackathon", "Port Hackathon", "Hill Hackathon"}


def test_a_search_that_pads_its_results_does_not_fill_the_directory(web, profile, fetcher, db_url):
    store = Store(db_url)
    store.init()
    s = Sites(store, fetcher, out=lambda m: None)
    assert s.learn(profile, [web.base + "/search/hackathon"]) == {"learned": 1}
    s.harvest(profile)
    with store.connect() as c:
        names = {r["name"] for r in c.execute("SELECT canonical->>'name' AS name FROM entities")}
    assert names == {f"Delta Hackathon {i}" for i in range(6)} | {"Harbour Jam"}      # its own page says it is one
    assert not any("page=6" in u for u, _ in web.hits)                                 # and it stops turning pages of padding


def test_indian_amounts():
    got = [R.money(x) for x in ("₹10 Lakh in prizes", "Rs. 1 Crore +", "₹1L", "₹2.75 lakh", "$5 L", "INR 21k")]
    assert got == ["INR 1000000", "INR 10000000", "INR 100000", "INR 275000", "USD 5", "INR 21000"]


def test_a_dead_address_says_so(web, profile, fetcher):
    got = Learner(profile, fetcher, None).learn(web.base + "/gone/hackathons")
    assert got["status"] == "failed" and "http_404" in got["reason"] and any("starting from" in s for s in got["steps"])


def test_offset_and_cursor_requests():
    post = {"method": "POST", "url": "https://x.example/s", "body": json.dumps({"type": "open", "from": 0, "size": 10})}
    nxt = next_request({}, {"type": "param", "where": "body", "key": "from", "start": 0, "step": 10}, post, None, 2)
    assert json.loads(nxt["body"]) == {"type": "open", "from": 20, "size": 10}
    cur = {"type": "cursor", "where": "query", "key": "after", "path": "page.end"}
    get = {"method": "GET", "url": "https://x.example/l?after=a"}
    assert next_request({}, cur, get, {"page": {"end": "b9"}}, 1)["url"] == "https://x.example/l?after=b9"
    assert next_request({}, cur, get, {"page": {"end": None}}, 1) is None


def test_redesigned_site_is_noticed_and_relearned(web, browser, profile, fetcher, db_url):
    store = Store(db_url)
    store.init()
    said = []
    s = Sites(store, fetcher, out=said.append, renderer=browser)
    assert s.learn(profile, [web.base + "/app/hackathons", web.base + "/wall/hackathons"]) == {"learned": 1, "blocked": 1}
    first = s.harvest(profile)
    assert first["new_entities"] == 25 and first.get("ingest_errors", 0) == 0
    again = s.harvest(profile)
    assert again.get("new_entities", 0) == 0                                            # the same records are the same entities
    web.key = "items"                                                                   # the data call changes its shape
    said.clear()
    third = s.harvest(profile)
    assert any("relearned" in m for m in said) and third.get("new_entities", 0) == 0
    with store.connect() as c:
        row = c.execute("SELECT canonical FROM entities ORDER BY id LIMIT 1").fetchone()["canonical"]
    assert row["location"] == "Pune" and row["team_size"] == "2-4" and row["organizer"].startswith("Club")


def test_what_did_not_change_is_not_read_again_and_a_run_stops_at_its_aim(web, browser, profile, fetcher, db_url):
    store = Store(db_url)
    store.init()
    profile.admission = {**profile.admission, "must_have": [], "one_of": [], "min_important": 0, "strict": False}
    s = Sites(store, fetcher, out=lambda m: None, renderer=browser)
    s.signups = lambda *a, **k: Counter()                                              # it opens pages of its own
    s.learn(profile, [web.base + "/app/hackathons"])
    items = lambda: sum("/api/item/" in u for u, _ in web.hits)      # noqa: E731
    web.hits.clear()
    first = s.harvest(profile, aim=10)
    assert first["new_entities"] == 10 and first["new_left_for_next_run"] == 15 and items() == 10
    web.hits.clear()
    rest = s.harvest(profile)                                                           # no aim: all the others, and only those
    assert rest["new_entities"] == 15 and rest["unchanged"] == 10 and items() == 15
    web.events[3]["headline"]["title"] += " Reloaded"
    web.hits.clear()
    third = s.harvest(profile)
    assert items() == 1 and third["unchanged"] == 24 and third.get("new_entities", 0) == 0
    web.hits.clear()
    s.harvest(profile, reread=True)
    assert items() == 25
    with store.connect() as c:
        assert c.execute("SELECT count(DISTINCT last_seen) n FROM entities").fetchone()["n"] == 1      # unchanged is still seen


# ---- scoring sites over time ---------------------------------------------------------------------------
class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def line(at, live=20, only=20, new=0, ok=True, fill=0.5):
    return {"at": NOW + timedelta(days=at), "ok": ok, "live": live, "only_here": only, "new": new, "fill": fill}


def test_score_separates_a_rich_site_from_a_copycat_a_still_one_and_a_broken_one(profile):
    r, end = profile.site_scoring, NOW + timedelta(days=35)
    get = lambda **k: score.assess([line(d, **{**k, "new": k.get("new", 0) if d else 20}) for d in range(0, 36, 5)], r, end)   # noqa: E731
    rich, copy, still = get(new=3), get(only=0, live=3, new=0), get(new=0)
    assert rich["score"] > 75 > still["score"] > copy["score"]
    assert score.verdict(rich, r, "https://rich.example", end) is None and "score" in score.verdict(copy, r, "https://copy.example", end)
    assert score.verdict(copy, {**r, "keep": ["copy.example"]}, "https://copy.example/x", end) is None        # the user's word is final
    young = score.assess([line(0, live=0, only=0), line(2, live=0, only=0)], r, NOW + timedelta(days=3))
    assert young["parts"]["fresh"] is None and score.verdict(young, r, "https://young.example", NOW + timedelta(days=3)) is None
    assert get(new=3, ok=False)["parts"]["reliable"] == 0


def test_a_site_that_stops_updating_is_retired_rechecked_and_comes_back(web, fetcher, db_url):
    p = load_profile(ROOT / "profiles" / "hackathons.yaml", {"site_scoring": {"min_harvests": 3, "min_age": "10d", "stale_after": "30d", "recheck_after": "20d"}, "admission": {"strict": True}})
    store, clock, said = Store(db_url), Clock(), []
    store.init()
    web.events = events(12, start=200)
    s = Sites(store, fetcher, out=said.append, clock=clock)
    url = web.base + "/plain/hackathons"
    s.learn(p, [url])

    def after(days):
        said.clear()
        clock.now += timedelta(days=days)
        web.hits.clear()
        return s.harvest(p)

    def state():
        with store.connect() as c:
            return c.execute("SELECT status, reason FROM site_plans").fetchone()
    for d in (0, 10, 10):
        after(d)
        assert state()["status"] == "learned"
    assert after(11)["retired"] == 1 and "nothing new for 31 days" in state()["reason"]
    assert after(5)["sites"] == 0 and not any(u.startswith("/plain/hackathons") for u, _ in web.hits)                         # not visited while retired
    with store.connect() as c:
        assert c.execute("SELECT count(*) AS n FROM entities WHERE status='active'").fetchone()["n"] == 12      # its records stay
    assert after(16)["sites"] == 1 and state()["status"] == "retired"      # looked at once more: still nothing new
    web.events = events(15, start=200)
    assert after(21)["readmitted"] == 1 and state()["status"] == "learned"
    assert "retired" not in after(5) and state()["status"] == "learned"    # judged from its return, not on its past


def test_scoring_rules_are_checked_before_anything_runs():
    with pytest.raises(ProfileError) as e:
        load_profile(ROOT / "profiles" / "hackathons.yaml", {"site_scoring": {"retire_below": 400, "stale_after": "soon", "wieghts": {}}})
    assert all(k in str(e.value) for k in ("retire_below", "stale_after", "wieghts"))


# ---- what may be listed -----------------------------------------------------------------------------------
def test_only_proven_hackathons_with_the_key_facts_are_listed(profile):
    full = {"url": "https://x.example/e", "startDate": day(5), "endDate": day(6), "location": "Pune",
            "organizer": "Club", "description": "Teams build working things over one weekend.", "themes": ["AI"],
            "registration_url": "https://x.example/e/register", "registration_deadline": day(4)}
    seen = lambda how=None: [{"lead_url": "https://x.example", "evidence": {admit.CATEGORY: {"raw": how}} if how else {}}]     # noqa: E731
    why = lambda name, obs=None, **f: admit.judge(profile, {**full, "name": name, **f}, obs or seen())                        # noqa: E731
    assert why("Pune Hackathon 2027") == [] and why("Hiring Hackathon 2027") == [] and why("Hackathon at the Dev Conference") == []
    assert why("DeltaHacks 12", seen("its own page")) == [] and why("Ethon", seen("a list whose records show it")) == []
    for name in ("Roller Disco", "DeltaHacks 12", "Ethon"):
        assert why(name) == ["nothing shows it is the right category"]
    assert why("Hackathon Workshop") and why("Women in Tech Networking", seen("a list whose records show it")) and why("Cancelled: Pune Hackathon")
    assert why("Pune Hackathon", location=None) == ["no location or participation_mode"]
    assert why("Pune Hackathon", location=None, participation_mode="remote") == []
    assert why("Pune Hackathon", registration_deadline=None) == ["no registration_deadline"] and why("Pune Hackathon", startDate=None) == ["no startDate"]
    assert why("Pune Hackathon", registration_url=None) == ["no registration_url"]
    assert why("Pune Hackathon", themes=None, organizer=None, description=None) == ["only 2 of the important fields, 3 needed"]


def test_tightening_the_rules_trims_the_directory_and_loosening_them_refills_it(web, fetcher, db_url):
    store = Store(db_url)
    store.init()
    load = lambda **k: load_profile(ROOT / "profiles" / "hackathons.yaml", {"admission": {"strict": True, **k}})     # noqa: E731
    s = Sites(store, fetcher, out=lambda m: None)
    s.learn(load(), [web.base + "/plain/hackathons"])
    assert s.harvest(load())["listed"] == 25
    with store.connect() as c:
        n = admit.review(c, load(must_have=["prize_pool"]))
        assert (n["trimmed"], n["listed"]) == (25, 0) and admit.report(c, load())[0][0] == "no prize_pool"
        assert admit.review(c, load())["let_in"] == 25


def test_a_label_every_record_carries_proves_nothing(profile):
    h = Harvest(profile, None)
    rows = [{"title": n, "kind": "hackathon", "link": f"https://x.example/{p}", "start": day(9)} for n, p in
            (("Pune Hackathon", "e/1"), ("Brand Trivia", "quiz/2"), ("Call for Articles", "competitions/3"), ("Robo Race", "e/4"), ("Ad Night", "e/5"))]
    plan = {"columns": {k: {"col": c, "score": 1, "transform": None} for k, c in (("name", "title"), ("url", "link"), ("startDate", "start"))}, "topical": True}
    doubted = []
    assert [f["name"] for f, _, _ in h.read(rows, plan, "https://x.example", doubted)] == ["Pune Hackathon"]
    assert {f["name"] for f, _, _ in doubted} == {"Robo Race", "Ad Night"}       # the rest is filed under something else


def test_one_event_told_by_several_sites_is_one_record_and_two_cities_are_two(profile):
    a = {"name": "HackIllinois 2027", "startDate": "2027-02-26", "location": "Urbana-Champaign, IL", "organizer": "UIUC"}
    b = {"name": "HackIllinois", "startDate": "2027-02-26T17:00:00+00:00", "location": "Urbana, Illinois, US", "organizer": "Major League Hacking (MLH)"}
    assert match.decide(profile, a, b)[0] == "merge"
    assert match.decide(profile, {**a, "location": "Metz"}, {**b, "location": "Rennes"})[0] != "merge"
    assert match.decide(profile, a, {**b, "startDate": "2027-03-08"})[0] != "merge"


def test_a_page_that_sends_its_own_key_is_read_in_the_browser_and_the_key_is_never_kept(web, browser, profile, fetcher):
    got = Learner(profile, fetcher, browser).learn(web.base + "/keyed/hackathons")
    plan = got["plans"][0]
    assert plan["access"] == "watched" and "s3cret" not in json.dumps(got)
    web.hits.clear()
    assert len(Harvest(profile, fetcher).listing(plan, renderer=browser)[0]) == 25
    assert not any(u.startswith("/api/keyed") and ua.startswith("TestBot") and "Mozilla" not in ua and "reader" not in ua for u, ua in web.hits)


def test_a_call_that_answers_without_the_key_its_page_sends_is_asked_plainly(web, browser, profile, fetcher):
    got = Learner(profile, fetcher, browser).learn(web.base + "/signed/hackathons")
    plan = got["plans"][0]
    assert plan["access"] == "api" and "s3cret" not in json.dumps(got) and "apikey" not in json.dumps(got).lower()
    assert len(Harvest(profile, fetcher).listing(plan)[0]) == 25                          # and no browser is needed


def test_records_that_turn_out_to_be_one_are_joined_and_can_be_split_again(profile, db_url):
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.ingest import ingest, split_observation, sweep
    store = Store(db_url)
    store.init()
    base = {"organizer": "Club", "description": "A hackathon.", "themes": ["AI"], "endDate": "2027-02-07", "startDate": "2027-02-06"}
    recs = [("site:a.example|1", "North Hacks", "Oak Hall", "https://north.devpost.example/"), ("site:b.example|2", "North Hacks 2027", "Vancouver", "https://north.devpost.example/"),
            ("site:c.example|3", "CS Hackathon", "Metz", "https://c.example/metz"), ("site:c.example|4", "CS Hackathon", "Rennes", "https://c.example/rennes"),
            ("site:d.example|5", "Pearl Hacks", "Chapel Hill, NC", "https://pearl.example"), ("site:d.example|6", "Pearl Hacks", "Chapel Hill, NC", "https://d.example/pearl")]
    with store.connect() as c:
        for sid, name, loc, url in recs:
            f = {**base, "name": name, "location": loc, "url": url}
            ingest(c, profile, Candidate(f, {k: {"raw": str(v)} for k, v in f.items()}, sid, url), url=url, doc_key=None, priority=2, lead_url=url,
                   content_hash=sid, run_id=None, now=NOW, stats=Counter())
        sweep(c, profile, NOW)
        left = [r["n"] for r in c.execute("SELECT canonical->>'name' AS n FROM entities WHERE status='active' ORDER BY id")]
        assert len(left) == 4 and left.count("CS Hackathon") == 2                            # one, two cities, one
        split_observation(c, profile, c.execute("SELECT id FROM observations WHERE source_id='site:d.example|6'").fetchone()["id"], NOW)
        assert c.execute("SELECT count(*) AS n FROM entities WHERE status='active'").fetchone()["n"] == 5


def test_a_record_without_a_website_gets_its_page_on_the_listing_site(profile):
    sem = R.Semantics(profile)
    col = {"name": {"col": "t", "transform": None}, "url": {"col": "site", "transform": None, "else": "template:https://x.example/e/{slug}"}}
    read = lambda row: R.read_row(row, col, sem, None)[0]["url"]      # noqa: E731
    assert read({"t": "A", "slug": "a", "site": "https://a.example/x"}) == "https://a.example/x" and read({"t": "B", "slug": "b"}) == "https://x.example/e/b"


def test_placeholder_names_are_not_listed(profile):
    f = {"url": "https://x.example/e", "startDate": day(5), "endDate": day(6), "location": "Pune", "organizer": "C", "description": "A hackathon.", "themes": ["AI"]}
    for n in ("N/A", "Hackathon", "hacks test", "Policy Hackathon Q&A session"):
        assert admit.judge(profile, {**f, "name": n}, [{"lead_url": None, "evidence": {admit.CATEGORY: {}}}]), n


def test_filler_wrong_dates_and_other_kinds_of_thing_are_held(profile):
    full = {"url": "https://x.example/e", "startDate": day(5), "endDate": day(6), "location": "Pune",
            "organizer": "Club", "description": "Teams build working things over one weekend.", "themes": ["AI"],
            "registration_url": "https://x.example/e/register", "registration_deadline": day(4)}
    listed = [{"lead_url": "https://x.example", "evidence": {admit.CATEGORY: {"raw": "a list whose records show it"}}}]
    why = lambda name, **f: admit.judge(profile, {**full, "name": name, **f}, listed)      # noqa: E731
    assert why("Boilermake XIV") == []                                                     # a brand name on a trusted list is fine
    assert "important" in why("DeltaHacks", description="Join DeltaHacks", themes=None, organizer=None)[0]              # says nothing: not a description
    assert admit.empty(profile, {"name": "DeltaHacks", "organizer": "Club", "description": "DeltaHacks hosted by Club."}, "description")
    assert "no location" in why("DeltaHacks", location={"@type": "Place", "url": "https://x.example/e"})[0]
    assert why("Open Hackathon", startDate="2035-08-17", endDate="2035-08-17")[0] == "starts too far ahead to be real"
    assert why("Open Hackathon", registration_deadline="2025-04-12") == ["its closing date belongs to another year"]
    assert "something else" in why("Build Challenge 2026", description="Build Challenge is a fast-paced online quiz for students.")[0]
    assert why("Build Night", description="Build Night is a hackathon with a short workshop for students.") == []
    assert why("Full Stack Developer Specialist") and why("Free Live Demo Class: Hack Your First Website")
    assert "never says" in why("Spring Gala", description="An evening of music, food and dancing for the whole town. " * 5)[0]


def test_one_event_told_with_different_first_days_is_one(profile):
    from brabble.engine import match
    a = {"name": "CodeBuild 2.0", "url": "https://one.example/a", "startDate": day(2), "endDate": day(40), "location": "Delhi"}
    b = {**a, "url": "https://two.example/b", "startDate": day(39)}                        # entries open / the day itself
    assert match.decide(profile, a, b)[0] == "merge"
    assert match.decide(profile, a, {**b, "location": "Berlin"})[0] != "merge"             # another town
    assert match.decide(profile, a, {**b, "endDate": day(80), "startDate": day(79)})[0] != "merge"
    moved = {**a, "startDate": day(30), "endDate": day(31)}
    assert match._same_occasion(profile, a, moved, strict=True)                            # same name, same address: its dates moved
    assert not match._same_occasion(profile, a, {**moved, "startDate": day(300), "endDate": day(301)}, strict=True)   # next edition


def test_what_every_page_of_a_site_says_proves_nothing(profile):
    from types import SimpleNamespace as NS
    page = lambda title, text: f"<html><head><title>{title}</title></head><body><h1>{title}</h1><div>Join hackathon</div><p>{text}</p><div>Email the hackathon manager</div></body></html>".encode()      # noqa: E731
    pages = {"https://a.host.example/": page("Drawing Prize", "Draw a picture and win."),
             "https://b.host.example/": page("Machine Age", "This hackathon runs a weekend.</p><p>At the hackathon you build."),
             "https://c.host.example/": page("Other", "Something else.")}
    h = Harvest(profile, NS(fetch=lambda u: NS(ok=True, body=pages[u], final_url=u, status=200)))
    row = lambda n: {"name": n, "url": "https://x.example/1"}       # noqa: E731
    assert not h.proven(row("Drawing Prize"), {}, h.proof("https://a.host.example/", "https://c.host.example/")[2])
    assert h.proven(row("Machine Age"), {}, h.proof("https://b.host.example/", "https://c.host.example/")[2])


def test_a_page_that_stops_proving_itself_loses_its_place(profile, db_url):
    from collections import Counter
    from brabble.engine.ingest import ingest
    from brabble.engine.extract import Candidate
    store = Store(db_url)
    store.init()
    fields = {"name": "Drawing Prize", "url": "https://a.host.example/p", "startDate": day(5), "endDate": day(6), "location": "Pune",
              "organizer": "Club", "description": "Teams draw pictures over one weekend.", "themes": ["Art"],
              "registration_url": "https://x.example/e/register", "registration_deadline": day(4)}
    with store.connect() as c:
        ingest(c, profile, Candidate(dict(fields), {admit.CATEGORY: {"raw": "its own page"}}, source_id="site:host.example|p", url=fields["url"]),
               url=fields["url"], doc_key=None, priority=2, lead_url="https://host.example", content_hash="x", run_id=None, now=NOW, stats=Counter())
        assert c.execute("SELECT published FROM entities").fetchone()["published"]
    Sites(store, None)._disown(profile, "site:host.example|p", None, NOW)
    with store.connect() as c:
        e = c.execute("SELECT published, held FROM entities").fetchone()
    assert not e["published"] and e["held"] == ["nothing shows it is the right category"]


def test_the_sign_up_button_is_found_and_its_imitations_are_not(profile):
    from brabble.engine import signup
    at = lambda body, url="https://x.example/e/one": signup.button(signup.parse(f"<html><body>{body}</body></html>"), url)[0]      # noqa: E731
    here = "https://x.example/e/one"
    assert at('<a href="https://forms.example/abc">Register Now</a>') == "https://forms.example/abc"
    assert at("<button>Apply now</button>") == here                                         # opens in place
    assert at('<a href="/e/one/register?flow=1">Join hackathon</a>') == here + "/register"
    assert at("<button>Who can participate?</button><button>How do I apply</button>") is None
    assert at('<a href="/signup">Register</a><a href="/registration/student?x=1">Register</a>') is None      # an account with the site
    assert at('<a href="https://t.me/channel">Join Now</a>') is None
    assert at('<a href="https://tool.example/free">Sign up for Some Tool Cloud</a>') is None
    assert at('<button>Register</button><a href="https://forms.example/abc">Register on organizer site</a>') == "https://forms.example/abc"


def test_a_closing_date_is_taken_only_where_one_is_stated(profile):
    """Sentences are read for what they say, however they are worded."""
    from brabble.engine import signup
    h = Harvest(profile, None)
    read = lambda t: h.sem.value(signup.CLOSES, signup.CLOSES, t, h.ctx("https://x.example/"))      # noqa: E731
    def day_of(body, how=signup.closes):
        page = f"<html><body>{body}</body></html>"
        got = how(signup.parse(page), page, read) if how is signup.closes else how(signup.parse(page), read)
        return str(got[0])[:10]
    entries = {"<p>Applications close on 21 Dec 2026</p>": "2026-12-21",
               "<p>Registration will close on January 3, 2027.</p>": "2027-01-03",
               "<p>Last day to apply is 3rd Jan 2027.</p>": "2027-01-03",
               "<p>Hurry! You can sign up until January 9, 2027</p>": "2027-01-09",
               "<p>Get your team registered by Jan 12, 2027 — spots are limited.</p>": "2027-01-12",
               "<p>Don't miss out: entries are accepted till 15th January 2027</p>": "2027-01-15",
               "<dl><dt>Registration Deadline</dt><dd>20 Jan 2027</dd></dl>": "2027-01-20",
               "<p>Registrations open from 1 Dec 2026 and close on 10 Jan 2027.</p>": "2027-01-10",
               "<p>The window for applying shuts on 8 January 2027.</p>": "2027-01-08",
               "<p>Check the registration deadline, so register well before the event starts on 19 December 2026</p>": "None",
               "<p>Registrations open on 1 Dec 2026 and the event runs on 5 Feb 2027.</p>": "None",
               "<p>Submission deadline: 5 January 2027</p>": "None"}                # handing in is not signing up
    for body, want in entries.items():
        assert day_of(body) == want, body
    hand_in = {"<p>Submission deadline: 5 January 2027</p>": "2027-01-05",
               "<p>Projects are due January 30, 2027.</p>": "2027-01-30",
               "<p>Submit your project before 21 Feb 2027 at 11:45am EST.</p>": "2027-02-21",
               "<table><tr><th>Period</th><th>Begins</th><th>Ends</th></tr><tr><td>Submissions</td><td data-iso-date='2027-02-14T00:00:00-05:00'>"
               "February 14</td><td data-iso-date='2027-02-21T11:45:00-05:00'>February 21</td></tr></table>": "2027-02-21",
               "<p>Applications close on 21 Dec 2026</p>": "None"}
    for body, want in hand_in.items():
        assert day_of(body, signup.hand_in) == want, body
    offer = {"@type": "Event", "startDate": "2027-02-01", "offers": [{"availabilityEnds": "2027-01-20T10:00:00Z"}]}
    assert day_of(f'<script type="application/ld+json">{json.dumps(offer)}</script>') == "2027-01-20"


def test_with_no_day_entries_close_the_day_work_is_due_stands_in_and_says_so(profile, db_url):
    """A page that gives no closing day for entries but links its schedule: the last day to hand in work is taken,
    marked as such, and gives way to a closing day for entries as soon as one is known."""
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.fetch import FetchResult
    from brabble.engine.ingest import ingest
    store = Store(db_url)
    store.init()
    end = NOW + timedelta(days=30)
    pages = {"/": f"<html><body><h1>Oak Hackathon</h1><a href='https://oak.example/register'>Join hackathon</a><a href='/details/dates'>View schedule</a></body></html>",
             "/details/dates": "<html><body><table><tr><th>Period</th><th>Begins</th><th>Ends</th></tr><tr><td>Submissions</td>"
                               f"<td data-iso-date='{day(20)}'>x</td><td data-iso-date='{end.isoformat()}'>y</td></tr></table></body></html>"}

    class F(HttpFetcher):
        def fetch(self, url, etag=None, last_modified=None):
            p = urlsplit(url)
            body = pages.get(p.path) if p.hostname == "oak.example" and p.path in pages else "<html><body>Sign in</body></html>"
            return FetchResult(url, 200, url, body.encode(), "text/html")
    f = {"name": "Oak Hackathon", "url": "https://oak.example/", "startDate": day(20)[:10], "endDate": end.date().isoformat(), "participation_mode": "online"}
    with store.connect() as c:
        ingest(c, profile, Candidate(f, {}, "site:s.example|1", f["url"]), url=f["url"], doc_key=None, priority=2, lead_url=f["url"], content_hash="1", run_id=None, now=NOW, stats=Counter())
    Sites(store, F(min_delay=0, retries=0, name="TestBot")).signups(profile, now=NOW, every="0h")
    with store.connect() as c:
        e = c.execute("SELECT canonical FROM entities WHERE status='active'").fetchone()["canonical"]
        assert e["registration_deadline"][:10] == end.date().isoformat() and e["deadline_kind"] == "submission"
        g = {**f, "registration_deadline": day(10)[:10]}
        ingest(c, profile, Candidate(g, {}, "site:t.example|1", f["url"]), url=f["url"], doc_key=None, priority=2, lead_url=f["url"], content_hash="2", run_id=None, now=NOW, stats=Counter())
        e = c.execute("SELECT canonical FROM entities WHERE status='active'").fetchone()["canonical"]
    assert e["registration_deadline"][:10] == day(10)[:10] and e["deadline_kind"] == "registration"


def test_a_link_many_events_share_is_nobodys(profile, db_url):
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.ingest import ingest
    store = Store(db_url)
    store.init()
    with store.connect() as c:
        for i, name in enumerate(("Oak Hacks", "Pine Hacks", "Elm Hacks", "Birch Hacks")):
            f = {"name": name, "url": f"https://s.example/{i}", "startDate": day(5 + 10 * i), "registration_url": "https://s.example/account" if i < 3 else "https://forms.example/b"}
            ingest(c, profile, Candidate(f, {}, f"site:s.example|{i}", f["url"]), url=f["url"], doc_key=None, priority=2, lead_url=f["url"],
                   content_hash=str(i), run_id=None, now=NOW, stats=Counter())
    Sites(store, None)._unshare(profile, None, NOW)
    with store.connect() as c:
        left = {r["n"]: r["l"] for r in c.execute("SELECT canonical->>'name' n, canonical->>'registration_url' l FROM entities WHERE status='active'")}
    assert left.pop("Birch Hacks") == "https://forms.example/b" and not any(left.values())


def test_a_styled_box_is_a_button_and_an_advert_is_not(profile):
    from brabble.engine import signup
    page = signup.parse("""<html><head><title>Oak Hackathon</title></head><body><div class="register_btn">Register</div>
        <a href="https://shop.example/contest">Great Brand Contest 2027 REGISTER NOW!</a></body></html>""")
    assert signup.button(page, "https://x.example/e/oak")[0] == "https://x.example/e/oak"
    page = signup.parse('<html><head><title>All Things Oak 2027</title></head><body><a href="https://oak.example/in">Register for All Things Oak 2027</a></body></html>')
    assert signup.button(page, "https://x.example/e/oak")[0] == "https://oak.example/in"


def test_the_day_it_ends_is_not_the_day_entries_close(profile):
    sem = R.Semantics(profile)
    assert sem.name_score("registration_deadline", "edition.recorded.endDate") == 0
    for col in ("regnRequirements.end_regn_dt", "settings.reg_ends_at", "registrationEnd", "signupDeadline", "application_deadline"):
        assert sem.name_score("registration_deadline", col) > 0.5


def test_a_banner_is_no_place_to_sign_up(profile):
    from brabble.engine import signup
    page = signup.parse('<html><body><a href="https://img.host.example/https%3A%2F%2Fcdn.host.example%2F1/original">Register</a><a href="/a/poster.png">Register now</a></body></html>')
    assert signup.button(page, "https://x.example/e/oak")[0] is None
    sem = R.Semantics(profile)
    assert sem.value("registration_url", "image", "https://img.host.example/https%3A%2F%2Fcdn.host.example%2Fimages%2F1%2Foriginal.1?s=2", None) is None


def test_a_year_after_an_apostrophe_is_still_a_year():
    assert match.name_key("Defy’27") == match.name_key("DeFy'27") == match.name_key("Defy 2027") == "defy"


def test_reading_a_page_again_loses_nothing(profile, db_url):
    """The second reading finds the same closing date; a third that finds no button or date keeps what was read."""
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.fetch import FetchResult
    from brabble.engine.ingest import ingest
    store = Store(db_url)
    store.init()
    served = {}

    class F(HttpFetcher):
        def fetch(self, url, etag=None, last_modified=None):
            return FetchResult(url, 200, url, served["page"].encode(), "text/html")
    url, closes = "https://s.example/e/oak", (NOW + timedelta(days=10)).strftime("%d %B %Y")
    good = f"<html><body><h1>Oak Hackathon</h1><button>Register now</button><p>Registration closes on {closes}</p></body></html>"
    f = {"name": "Oak Hackathon", "url": url, "startDate": day(20)[:10], "endDate": day(21)[:10], "participation_mode": "online"}
    with store.connect() as c:
        ingest(c, profile, Candidate(f, {}, "site:s.example|1", url), url=url, doc_key=None, priority=2, lead_url=url, content_hash="1", run_id=None, now=NOW, stats=Counter())
    seen = []
    for i, body in enumerate((good, good, good, "<html><body><h1>Oak Hackathon</h1><p>Loading</p></body></html>")):
        served["page"] = body
        Sites(store, F(min_delay=0, retries=0, name="TestBot")).signups(profile, now=NOW + timedelta(hours=i), every="0h")
        with store.connect() as c:
            e = c.execute("SELECT canonical FROM entities WHERE status='active'").fetchone()["canonical"]
        seen.append((e.get("registration_url"), str(e.get("registration_deadline"))[:10]))
    assert seen == [(url, day(10)[:10])] * 4


def test_one_page_that_breaks_the_reading_does_not_stop_the_others(profile, db_url):
    """A page whose reading fails is counted and passed over; the other pages of that site are still read."""
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.fetch import FetchResult
    from brabble.engine.ingest import ingest
    store = Store(db_url)
    store.init()
    closes = (NOW + timedelta(days=10)).strftime("%d %B %Y")

    class F(HttpFetcher):
        def fetch(self, url, etag=None, last_modified=None):
            if url.endswith("/bad"):
                raise RuntimeError("a page nobody expected")
            return FetchResult(url, 200, url, f"<html><body><h1>Elm Hackathon</h1><button>Register now</button><p>Registration closes on {closes}</p></body></html>".encode(), "text/html")
    with store.connect() as c:
        for name, path in (("Ash Hackathon", "/bad"), ("Elm Hackathon", "/elm")):
            u = f"https://t.example/e{path}"
            f = {"name": name, "url": u, "startDate": day(20)[:10], "endDate": day(21)[:10], "participation_mode": "online"}
            ingest(c, profile, Candidate(f, {}, f"site:t.example|{path}", u), url=u, doc_key=None, priority=2, lead_url=u, content_hash=path, run_id=None, now=NOW, stats=Counter())
    said = []
    n = Sites(store, F(min_delay=0, retries=0, name="TestBot"), out=said.append).signups(profile, now=NOW, every="0h")
    with store.connect() as c:
        elm = c.execute("SELECT canonical FROM entities WHERE canonical->>'name'='Elm Hackathon'").fetchone()["canonical"]
    assert n["signup_errors"] == 1 and any("a page nobody expected" in s for s in said)
    assert str(elm.get("registration_deadline"))[:10] == day(10)[:10]


def test_the_database_is_never_waited_on_forever(monkeypatch):
    from brabble.engine.store import limits
    got = limits()
    assert got["connect_timeout"] == 15 and "statement_timeout=600000" in got["options"] and got["keepalives"] == 1
    monkeypatch.setenv("DISCOVER_DB_STATEMENT_TIMEOUT", "0")
    monkeypatch.setenv("DISCOVER_DB_CONNECT_TIMEOUT", "5")
    got = limits()
    assert got["connect_timeout"] == 5 and "options" not in got


def test_the_worker_carries_on_after_a_failed_run(profile, db_url):
    from brabble.engine.run import Engine
    said, calls = [], []

    def also(p):
        calls.append(p.name)
        raise RuntimeError("database went away")
    e = Engine(db_url, out=said.append)
    e.due = lambda p, now=None: []
    e.worker([profile], once=True, also=also)
    assert calls == [profile.name] and any("database went away" in s for s in said)


def test_one_name_closing_the_same_day_is_one_and_the_real_day_wins(profile, db_url):
    from collections import Counter
    from brabble.engine.extract import Candidate
    from brabble.engine.ingest import ingest, sweep
    store = Store(db_url)
    store.init()
    rows = [("a.example", 1, "Oak Hackathon 2027", 2, 30), ("b.example", 2, "Oak Hackathon 2027", 45, 30), ("c.example", 2, "Oak Hackathon 2027", 5, 60)]
    with store.connect() as c:
        for host, prio, name, start, shut in rows:
            u = f"https://{host}/oak"
            g = {"name": name, "url": u, "startDate": day(start)[:10], "registration_deadline": day(shut)[:10], "registration_url": u}
            ingest(c, profile, Candidate(g, {}, f"site:{host}|1", u), url=u, doc_key=None, priority=prio, lead_url=u, content_hash=host, run_id=None, now=NOW, stats=Counter())
            c.execute("INSERT INTO observations(profile, source_id, entity_id, url, fields, evidence, priority, last_seen) SELECT %s, 'detail:signup|' || id, id, %s, '{}', '{}', 0, %s FROM entities "
                      "WHERE canonical->>'name' = 'Oak Hackathon 2027' ON CONFLICT DO NOTHING", (profile.name, "https://x.example/", NOW))      # every record's own sign-up reading: no site in common
        sweep(c, profile, NOW)
        left = [r["canonical"] for r in c.execute("SELECT canonical FROM entities WHERE status='active' ORDER BY id")]
    joined = [x for x in left if x["registration_deadline"][:10] == day(30)[:10]]
    assert len(joined) == 1 and joined[0]["startDate"][:10] == day(45)[:10]          # not the day entries opened


# ---- walking whole sites (explore.py) -----------------------------------------------------------------------
def _walk_world(w):
    """A site with a sitemap index, pages only links reach, an old one, a list, an article, and pages filled by a call."""
    import gzip
    ld = lambda name, start, about="": json.dumps({"@context": "https://schema.org", "@type": "Event", "name": name, "startDate": day(start)[:10],      # noqa: E731
                                                   "endDate": day(start + 1)[:10], "description": about or f"{name} runs a weekend.", "location": {"@type": "Place", "name": "Pune"}})
    page = lambda title, body="", data="": f"<html><head><title>{title}</title>" + (f"<script type='application/ld+json'>{data}</script>" if data else "") \
        + f"</head><body><h1>{title}</h1><p>{body}</p><p>{'Plain words about nothing much. ' * 14}</p></body></html>"      # noqa: E731
    rec = lambda n, s, more="": page(n, f"Registration closes on {(NOW + timedelta(days=s - 2)).strftime('%d %B %Y')}. <a href='/join/{s}'>Register now</a>{more}", ld(n, s))      # noqa: E731
    b = w.base
    return {
        "/robots.txt": ("text/plain", f"User-agent: *\nSitemap: {b}/maps/index.xml\n"),
        "/maps/index.xml": ("text/xml", f"<sitemapindex><sitemap><loc>{b}/maps/a.xml.gz</loc></sitemap></sitemapindex>"),
        "/maps/a.xml.gz": ("application/gzip", gzip.compress(f"<urlset><url><loc>{b}/e/alpha-hackathon</loc></url><url><loc>{b}/e/old-hackathon</loc></url>"
                                                             f"<url><loc>{b}/login</loc></url><url><loc>{b}/blog/ten-hackathons</loc></url><url><loc>{b}/e/jazz-night</loc></url></urlset>".encode())),
        "/home": ("text/html", page("Home", "<a href='/e/beta-hackathon'>Beta Hackathon</a> <a href='/login'>Log in</a> <a href='/e/alpha-hackathon'>Alpha</a>")),
        "/": ("text/html", page("Home", "Welcome")),
        "/e/alpha-hackathon": ("text/html", rec("Alpha Hackathon", 20)),
        "/e/beta-hackathon": ("text/html", rec("Beta Hackathon", 30, " <a href='/e/gamma-hackathon'>See also</a>")),
        "/e/gamma-hackathon": ("text/html", rec("Gamma Hackathon", 40)),
        "/e/old-hackathon": ("text/html", rec("Old Hackathon", -90)),
        "/e/jazz-night": ("text/html", rec("Jazz Night", 12)),
        "/blog/ten-hackathons": ("text/html", page("Ten hackathons to join", f"Start date: {day(9)[:10]}<br>Start date: {day(12)[:10]}<br>Start date: {day(15)[:10]}")),
    }


@pytest.fixture
def walked(web, db_url):
    pages, hits = _walk_world(web), []

    class F(HttpFetcher):           # the same fetcher, answering from memory
        def _answer(self, url):
            from brabble.engine.fetch import FetchResult
            p = urlsplit(url).path
            hits.append(p)
            if p not in pages:
                return FetchResult(url, 404, url, error="http_404")
            ctype, body = pages[p]
            return FetchResult(url, 200, url, body if isinstance(body, bytes) else body.encode(), ctype)

        def fetch(self, url, etag=None, last_modified=None):
            return self._answer(url)

        def request(self, method, url, body=None, headers=None):
            return self._answer(url)
    store = Store(db_url)
    store.init()
    s = Sites(store, F(min_delay=0, retries=0, name="TestBot"), out=lambda m: None)
    prof = load_profile(ROOT / "profiles" / "hackathons.yaml", {"admission": {"strict": True, "min_important": 0, "must_have": ["name", "url", "startDate"], "one_of": []}})
    with store.connect() as c:
        c.execute("INSERT INTO site_plans(profile, url_key, url, status) VALUES (%s,%s,%s,'empty')", (prof.name, web.base + "/home", web.base + "/home"))
    return s, prof, store, pages, hits


def _names(store):
    with store.connect() as c:
        return {r["n"] for r in c.execute("SELECT canonical->>'name' AS n FROM entities WHERE published")}


def test_a_site_is_walked_from_its_sitemap_and_its_links(walked):
    s, prof, store, pages, hits = walked
    n = s.crawl(prof, pages=50, workers=2)
    assert _names(store) == {"Alpha Hackathon", "Beta Hackathon", "Gamma Hackathon"}       # named by the map, by a link, by a link of a link
    assert n["in_sitemaps"] == 5 and n["past"] == 1 and "/login" not in hits               # not the old one, the jazz night, the article or the login
    with store.connect() as c:
        e = c.execute("SELECT canonical FROM entities WHERE canonical->>'name'='Alpha Hackathon'").fetchone()["canonical"]
    assert e["registration_deadline"][:10] == day(18)[:10] and e["registration_url"].endswith("/join/20")


def test_a_walk_goes_on_where_it_stopped_and_does_not_read_pages_twice(walked):
    s, prof, store, pages, hits = walked
    s.crawl(prof, pages=3, workers=1)
    first = [h for h in hits if h.startswith(("/e/", "/blog/"))]
    hits.clear()
    s.crawl(prof, pages=50, workers=1)
    again = [h for h in hits if h.startswith(("/e/", "/blog/"))]
    assert first and again and not set(first) & set(again)
    assert len(_names(store)) == 3


def test_sitemap_forms_and_hostile_files():
    from brabble.engine.explore import key_in_address, parse_sitemap, shape
    assert parse_sitemap(b"<urlset xmlns='http://www.sitemaps.org/schemas/sitemap/0.9'><url><loc>https://a.example/x</loc><lastmod>2026-12-01</lastmod></url></urlset>")[1][0][0] == "https://a.example/x"
    assert parse_sitemap(b"<!DOCTYPE x [<!ENTITY e SYSTEM 'file:///etc/hosts'>]><urlset><url><loc>&e;</loc></url></urlset>") == (False, [])
    assert parse_sitemap(b"not xml at all") == (False, [])
    assert shape("https://www.a.example/e/some-long-name-12") == shape("https://a.example/e/other") == "/e/*"
    assert shape("https://foo.a.example/") == "*.a.example/"
    rx = key_in_address([("https://a.example/h/one-1855669", "1855669"), ("https://a.example/h/two-1820748", "1820748")])
    assert rx.search("/h/three-1234567")[1] == "1234567"
    assert key_in_address([("https://a.example/h/one", "77"), ("https://a.example/h/two", "78")]) is None


def test_a_site_that_refuses_is_left_alone(walked):
    s, prof, store, pages, hits = walked
    from brabble.engine.fetch import FetchResult
    tried = []
    s.f.fetch = lambda url, **k: tried.append(url) or FetchResult(url, 403, url, blocked="http_403")
    assert s.crawl(prof, pages=50, workers=1)["stopped"] == 1 and len(tried) == 4


def test_the_sign_up_page_gives_the_closing_date_the_listing_leaves_out(walked):
    s, prof, store, pages, hits = walked
    b = pages["/e/alpha-hackathon"][1]
    import re
    pages["/e/alpha-hackathon"] = ("text/html", re.sub(r"Registration closes on [^.]*\.", "", b))
    pages["/join/20"] = ("text/html", f"<html><body><h1>Alpha</h1><p>Apply by {(NOW + timedelta(days=15)).strftime('%B %d, %Y')}</p></body></html>")
    pages["/e/beta-hackathon"] = ("text/html", re.sub(r"Registration closes on [^.]*\.", "", pages["/e/beta-hackathon"][1]))
    pages["/join/30"] = ("text/html", "<html><body><p>Apply by March 3, 2021</p></body></html>")        # last time's
    s.crawl(prof, pages=50, workers=1)
    with store.connect() as c:
        got = {r["n"]: r["d"] for r in c.execute("SELECT canonical->>'name' AS n, canonical->>'registration_deadline' AS d FROM entities")}
    assert got["Alpha Hackathon"][:10] == day(15)[:10] and got["Beta Hackathon"] is None


def test_a_dry_site_rests_and_a_shape_that_gives_nothing_is_left_alone(walked):
    """Pages that hold nothing: the walk stops after DRY of them and the site is skipped until it has rested. A shape
    that gave nothing in DEAD_SHAPE tries is not read again, in this run or the next."""
    from brabble.engine import explore
    s, prof, store, pages, hits = walked
    pages.clear()
    pages["/robots.txt"] = ("text/plain", f"Sitemap: http://127.0.0.1/maps/m.xml\n")
    plain = "<html><head><title>Note {0}</title></head><body><h1>Note {0}</h1><p>{1}</p></body></html>"
    locs = "".join(f"<url><loc>{{base}}/notes/n{i}</loc></url>" for i in range(80))
    with store.connect() as c:
        base = c.execute("SELECT url FROM site_plans").fetchone()["url"].rsplit("/", 1)[0]
    pages["/robots.txt"] = ("text/plain", f"Sitemap: {base}/maps/m.xml\n")
    pages["/maps/m.xml"] = ("text/xml", "<urlset>" + locs.format(base=base) + "</urlset>")
    for i in range(80):
        pages[f"/notes/n{i}"] = ("text/html", plain.format(i, "Nothing to see. " * 30))
    n = s.crawl(prof, pages=200, workers=1)
    read = [h for h in hits if h.startswith("/notes/")]
    assert n["dry"] == 1 and len(read) <= explore.DRY + 1, (dict(n), len(read), hits[:12])
    hits.clear()
    s.crawl(prof, pages=200, workers=1)                    # resting: not walked at all
    assert not hits
    with store.connect() as c:
        c.execute("UPDATE site_plans SET crawl_rest=NULL")
    s.crawl(prof, pages=200, workers=1)                    # back, but its dead shape stays unread
    assert not [h for h in hits if h.startswith("/notes/")]


def test_no_set_wait_but_one_request_at_a_time_and_a_pause_when_a_host_is_overloaded():
    import time
    from brabble.engine.fetch import HostLimiter
    lim = HostLimiter()
    t = time.monotonic()
    for _ in range(50):
        lim.wait("a.example")
    assert time.monotonic() - t < 0.2                       # no fixed pause
    assert lim.one("a.example") is lim.one("a.example") and lim.one("a.example") is not lim.one("b.example")
    lim.overloaded("a.example")
    lim.wait("a.example")
    t = time.monotonic()
    lim.wait("a.example")
    assert time.monotonic() - t >= 0.9                      # it asked us to slow down
    t = time.monotonic()
    lim.wait("b.example")
    assert time.monotonic() - t < 0.1                       # other hosts are not slowed


def test_a_page_with_control_characters_is_still_read():
    from brabble.engine import signup
    from brabble.engine.extract import visible_text
    from lxml import html as lhtml
    assert "Oak" in visible_text(signup.parse("<html><body><h1>Oak\x00</h1><p>Hi\x01 there\x1f</p></body></html>"))
    assert "there" in visible_text(lhtml.fromstring("<html><body><p>Hi there</p></body></html>"))


def test_a_heading_read_as_every_rows_name_is_not_a_name():
    from brabble.engine.sites import shared_names
    heading = [(None, {"name": "AI Events", "url": f"https://{h}/2027"}) for h in ("a.io", "b.com", "c.org", "d.net")]
    assert shared_names(heading, "name") == {"ai events"}
    series = [(None, {"name": "Python Meetup", "url": f"https://www.meetup.com/py/events/{i}", "location": f"Town {i}"}) for i in range(5)]
    assert shared_names(series, "name") == set()
    mixed = heading[:2] + [(None, {"name": f"Summit {i}", "url": f"https://e{i}.com"}) for i in range(6)]
    assert shared_names(mixed, "name") == set()      # two rows of eight: not the list's heading


def test_where_an_event_is_on_the_map_comes_from_its_page_never_from_a_guess():
    from lxml import html as lhtml
    from brabble.engine.enrich import point
    place = {"@type": "Place", "name": "Hall", "geo": {"@type": "GeoCoordinates", "latitude": "51.5140", "longitude": "-0.1480"}}
    assert point("", None, place)[:2] == (51.514, -0.148)
    page = '<html><head><meta property="place:location:latitude" content="12.9354"><meta property="place:location:longitude" content="77.6134"></head></html>'
    assert point(page, lhtml.fromstring(page), None)[:2] == (12.9354, 77.6134)
    link = '<a href="https://www.google.com/maps/search/?api=1&query=48.1305,11.5895">map</a>'
    assert point(link, lhtml.fromstring(link), None)[:2] == (48.1305, 11.5895)
    two = '{"lat": 40.7128, "lng": -74.0060} {"lat": 34.0522, "lng": -118.2437}'
    assert point(two, None, None) is None                 # two places on one page: which is the event's is not known
    assert point('{"latitude": 0.0, "longitude": 0.0}', None, None) is None
