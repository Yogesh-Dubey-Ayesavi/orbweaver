"""What a record's own page says of its prize, rounds, host and description."""
import json

import pytest

from brabble import ROOT
from brabble.engine import coverage, facts, signup
from brabble.engine.learn import Harvest
from brabble.engine.profile import load_profile


@pytest.fixture(scope="module")
def eyes():
    return Harvest(load_profile(ROOT / "profiles" / "hackathons.yaml"), None)


URL = "https://x.example/e/oak"
LONG = "Oak Hack brings students together to build tools for forests over one weekend, with mentors on hand at every table. " * 3


def test_values_beside_the_record_and_lists_inside_it_are_read(eyes):
    rec = {"uuid": "1", "name": "Oak Hack", "slug": "oak", "a": 1, "b": 2, "c": 3, "d": 4, "desc": LONG,
           "rounds": [{"id": 1, "title": "Idea"}, {"id": 2, "title": "Build"}, {"id": 3, "title": "Old", "is_hidden": 1}]}
    page = f"<html><body><h1>Oak Hack</h1><script id='s' type='application/json'>{json.dumps({'props': {'hackathon': rec, 'aggregatePrizeValue': 50000, 'aggregatePrizeCurrency': 'INR'}})}</script></body></html>"
    got, _ = facts.fill(eyes, page, URL, "Oak Hack", {})
    assert got["prize_pool"] == "INR 50000" and got["rounds"] == 2 and got["description"].startswith("Oak Hack brings")


def test_labels_and_sentences_fill_what_the_data_leaves_out(eyes):
    page = f"""<html><body><h1>Oak Hack</h1><p>{LONG}</p><p>Prize: $15,000.00</p><p>Organizer: Oak Club</p>
      <p>Teams go through three rounds before the finale.</p><h3>More hackathons</h3><p>Hosted by Pine Org</p><p>Prize pool $90,000</p></body></html>"""
    got, raws = facts.fill(eyes, page, URL, "Oak Hack", {})
    assert (got["prize_pool"], got["organizer"], got["rounds"]) == ("USD 15000", "Oak Club", 3)
    assert "three rounds" in raws["rounds"] and len(got["description"]) >= facts.STUB


def test_only_gaps_are_filled_but_a_stub_gives_way_to_the_text(eyes):
    page = f"<html><body><h1>Oak Hack</h1><p>{LONG}</p><p>Prize: $15,000</p></body></html>"
    got, _ = facts.fill(eyes, page, URL, "Oak Hack", {"prize_pool": "USD 1", "organizer": "A", "rounds": 1, "description": "Short."})
    assert set(got) == {"description"}
    assert facts.fill(eyes, page, URL, "Oak Hack", {"prize_pool": "USD 1", "organizer": "A", "rounds": 1, "description": LONG}) == ({}, {})


@pytest.mark.parametrize("lines,want", [
    (["Win from a prize pool of ₹1,50,000"], "INR 150000"), (["First prize", "$500", "Second prize: $300"], "USD 800"),
    (["Registration fee ₹199"], None), (["Last year's winner raised $2 million in funding"], None), (["Lunch costs $5"], None),
    (["4 winners", "A $20 PCBWay coupon for each member of the winning teams"], None), (["This is a no-cash prize. 1 year of Pro (worth $900 each/$3600 total value)"], None),
    (["1 winner: a 1-year VIP Membership ($360 value)"], None), (["1st Place", "$1,600 in cash", "2nd Place", "$1,100 in cash"], "USD 2700")])
def test_prizes(eyes, lines, want):
    assert facts.amount_said(facts.said_as(eyes.p)["prize_pool"], lines)[0] == want


@pytest.mark.parametrize("lines,want", [
    (["Round 1: Idea", "Send slides", "Round 2: Build", "Round 3 - Finale"], 3), (["It is held in two stages"], 2),
    (["Round 2 results are out"], None), (["We closed 3 funding rounds"], None), (["It runs for 24 hours"], None)])
def test_rounds(eyes, lines, want):
    assert facts.count_said(facts.said_as(eyes.p)["rounds"], lines)[0] == want


def test_hosts(eyes):
    say = facts.said_as(eyes.p)["organizer"]
    assert facts.doer_said(say, ["It is organised by the Robotics Club in collaboration with others."])[0] == "Robotics Club"
    assert facts.doer_said(say, ["Projects are presented by our teams."])[0] is None


def test_another_pages_facts_are_not_taken():
    root = signup.parse("<html><head><title>Pine Jam 2027</title></head><body><h1>Pine Jam</h1></body></html>")
    assert facts.about_it(root, "Pine Jam") and not facts.about_it(root, "Oak Summit Challenge")


def test_a_profile_can_build_on_another(tmp_path):
    from brabble.engine.profile import ProfileError
    events = load_profile(ROOT / "profiles" / "competitions.yaml")
    assert events.name == "competitions" and events.discovery["include"] == [] and not events.admission["strict"]
    assert events.admission["must_have"] == load_profile(ROOT / "profiles" / "hackathons.yaml").admission["must_have"]
    (tmp_path / "a.yaml").write_text("extends: b.yaml")
    (tmp_path / "b.yaml").write_text("extends: a.yaml")
    with pytest.raises(ProfileError):
        load_profile(tmp_path / "a.yaml")


def test_coverage_counts_each_fact(eyes):
    class Conn:
        def execute(self, *a):
            return [{"canonical": {"url": "https://a.example/1", "prize_pool": "USD 5", "description": LONG}, "published": True},
                    {"canonical": {"url": "https://a.example/2", "description": "Short"}, "published": False}]
    got = dict(coverage.rows(Conn(), eyes.p))["a.example"]
    assert (got["held"], got["listed"], got["prize_pool"], got["description"], got["rounds"]) == (2, 1, 1, 1, 0)


@pytest.mark.parametrize("said, rounds, want", [
    ("Exciting prizes worth ₹50,000 await the winners", [{"id": 1}, {"id": 2}, {"id": 3, "is_inactive": 1}], {"rounds": 2, "prize_pool": "INR 50000"}),
    ("₹3,00,000+ prizes awarded", [], {"prize_pool": "INR 300000"}),
    ("Certificates and $500 credit for all", [], {}),
])
def test_a_switch_is_no_count_and_a_sentence_can_name_the_prize(eyes, monkeypatch, said, rounds, want):
    """Even under a plan learned when 'show_rounds' was still taken for the number of rounds."""
    rec = {"title": "Oak Hack", "display_configs": {"show_rounds": 1}, "rounds": rounds, "overall_prizes": said}
    monkeypatch.setattr("brabble.engine.learn.detail_object", lambda *a: rec)
    plan = {"detail": {"access": "api", "columns": {"rounds": {"col": "display_configs.show_rounds", "score": 0.7, "transform": None}}}}
    got, _, _ = eyes.detail(plan, {"name": "Oak Hack", "url": URL}, {})
    assert got == want


def test_sums_carry_no_float_noise():
    from brabble.engine import normalize, records
    assert records.money(["USD 0.10", "USD 0.20"]) == "USD 0.3"
    assert normalize.p_money("₹2.2 lakh") == "INR 220000"


@pytest.mark.parametrize("line, want", [
    ("Rounds: 3", 3), ("Number of rounds - 2", 2),
    ("After the rounds, every team plays throughout the 24-hour challenge.", None),
    ("In all rounds the top 12 players advance.", None), ("Rounds: £100k to £1.3M", None),
])
def test_a_number_further_on_is_not_the_labels(eyes, line, want):
    from brabble.engine.learn import page_facts
    page = f"<html><body><h1>Oak Hack</h1><p>Registration deadline: 5 January 2027</p><p>Prize pool: $500</p><p>{line}</p></body></html>"
    assert page_facts(eyes, page.encode(), URL)[0].get("rounds") == want


def test_a_page_that_only_lists_an_event_leads_to_the_organisers_site():
    at = lambda body: signup.official(signup.parse(f"<html><body>{body}</body></html>"), URL)[0]      # noqa: E731
    assert at("<p>No preview. <a href='https://oak.example'>Visit</a> the site directly.</p>") == "https://oak.example"
    assert at("<a href='https://oak.example/2027'>Official event website</a>") == "https://oak.example/2027"
    assert at("<iframe src='https://oak.example/2027'></iframe><iframe src='https://www.youtube.com/embed/1'></iframe>") == "https://oak.example/2027"
    assert at("<a href='/events'>Visit website</a><a href='https://t.me/x'>Visit</a><a href='https://ads.example'>Visit our sponsors today</a>") is None
    assert at("<a href='https://a.example'>Visit website</a><a href='https://b.example'>Visit website</a>") is None


def test_the_link_on_the_name_is_the_records_own(eyes):
    from brabble.engine import records as R
    rows = [{"/div:card/a:college": f"College {i}", "/div:card/a:college@href": f"https://x.example/org/{i}",
             "/div:card/a:card-title": f"Oak Hack number {i}", "/div:card/a:card-title@href": f"https://x.example/event/{i}"} for i in range(6)]
    assert R.match_columns(rows, eyes.sem, eyes.ctx(URL))["url"]["col"] == "/div:card/a:card-title@href"


@pytest.mark.parametrize("text, want", [
    ("<h3>Round 1: Online</h3><p>Four questions.</p><h3>Round 2: Onsite finale</h3><p>Five questions.</p>", 2),
    ("<p>The event follows a two-round structure, beginning online.</p>", 2),
    ("<p>The competition will consist of a single round with many puzzles.</p>", 1),
    ("<p>Round 1</p><p>Date: day one</p>", 1),
    ("<p>Round 1 - Case submission</p><p>The best go to the final round.</p>", None),
    ("<p>Winners will be announced in two phases:</p>", None),
    ("<p>The event will consist of multiple rounds of rising difficulty.</p>", None),
])
def test_rounds_are_read_from_the_records_running_text(eyes, text, want):
    got, _ = facts.told(eyes.p, {"title": "Oak Hack", "details": f"<p>{LONG}</p>{text}"}, {})
    assert got.get("rounds") == want


def test_last_years_prize_is_not_this_years(eyes):
    assert facts.told(eyes.p, {"details": f"<p>{LONG}</p><p>It had a prize pool of over $9,000 in the last edition.</p>"}, {})[0] == {}


def test_a_window_to_register_in_is_not_when_it_is_held(eyes):
    reg = {"start_regn_dt": "2026-10-01T10:00:00+05:30", "end_regn_dt": "2026-12-31T10:00:00+05:30"}
    rec = {"start_date": reg["start_regn_dt"], "end_date": reg["end_regn_dt"], "reg": reg, "festival": {"start_date": "2027-01-28 00:00:00+05:30", "end_date": "2027-01-31 23:59:00+05:30"}}
    got, _ = facts.held(eyes, rec, {"registration_deadline": "2026-12-31T04:30:00+00:00"}, eyes.ctx(URL))
    assert got["startDate"].startswith("2027-01-27T18:30") and got["endDate"].startswith("2027-01-31")
    assert facts.held(eyes, {**rec, "start_date": "2027-01-29T10:00:00+05:30", "end_date": "2027-01-30T10:00:00+05:30"}, {}, eyes.ctx(URL)) == ({}, {})


REG = {"start_regn_dt": "2026-12-04T10:00:00+05:30", "end_regn_dt": "2027-01-13T10:00:00+05:30"}


def _held(eyes, **more):
    rec = {"start_date": REG["start_regn_dt"], "end_date": REG["end_regn_dt"], "reg": REG, **more}
    return facts.held(eyes, rec, {"registration_deadline": "2027-01-13T04:30:00+00:00"}, eyes.ctx(URL))[0]


def test_it_is_held_when_its_rounds_are_not_when_its_page_went_up(eyes):
    page_up = {"start_date": "2026-12-04 21:24:27+05:30", "end_date": "2027-02-28 18:00:00+05:30"}        # weeks long: no festival
    rounds = [{"details": [{"start_date": "2027-02-26T09:00:00+05:30", "end_date": "2027-02-28T18:00:00+05:30"}]},
              {"details": [{"start_date": "2027-01-14T09:00:00+05:30", "end_date": "2027-01-16T18:00:00+05:30"}]},
              {"is_hidden": 1, "details": [{"start_date": "2027-01-02T09:00:00+05:30"}]}]
    got = _held(eyes, festival=page_up, rounds=rounds)
    assert got["startDate"].startswith("2027-01-14") and got["endDate"].startswith("2027-02-28")
    assert _held(eyes, festival=page_up)["date_status"] == "not_stated"


def test_the_time_to_enter_is_not_a_round_of_the_event(eyes):
    part = lambda a, b: {"start_date": f"{a}T10:00:00+05:30", "end_date": f"{b}T10:00:00+05:30"}      # noqa: E731
    window = part("2026-12-05", "2027-01-13")
    got = _held(eyes, rounds=[window, part("2027-01-20", "2027-01-21")])
    assert got["startDate"].startswith("2027-01-20") and got["endDate"].startswith("2027-01-21")
    assert _held(eyes, rounds=[window])["startDate"].startswith("2026-12-05")              # a contest entered by taking part
    fest = part("2027-01-15", "2027-01-17")
    assert _held(eyes, rounds=[part("2026-12-23", "2027-01-12")], festival=fest)["startDate"].startswith("2027-01-15")


def test_things_said_to_be_worth_so_much_are_not_cash(eyes):
    things = [{"rank": "Top 10", "cash": 30000, "currencyCode": "INR", "prize_type": "kind"}]
    assert facts.summed(eyes.p, {"overall_prizes": "Prizes worth ₹30,000", "prizes": things}) == {}
    assert facts.summed(eyes.p, {"overall_prizes": "Cash prizes worth ₹30,000", "prizes": things})["prize_pool"][0] == "INR 30000"
    assert facts.summed(eyes.p, {"overall_prizes": "Win gift cards worth up to ₹2200"}) == {}


@pytest.mark.parametrize("line,first,last", [
    ("Dates: 26 to 28 February 2027, offline at IIT Jodhpur.", "2027-02-26", "2027-02-28"),
    ("Date: 11th–13th February 2027", "2027-02-11", "2027-02-13"),
    ("Date: 5 & 6 February 2027 (Friday & Saturday)", "2027-02-05", "2027-02-06"),
    ("Date: 20th January", "2027-01-20", "2027-01-20"),
    ("Registration fee: 650</p><p>Date: 11 February 2027", "2027-02-11", "2027-02-11"),
    ("Registration deadline:</p><p>20 January 2027", None, None),
    ("Registration deadline: 13 January 2027", None, None),
    ("Results: 20 January 2027", None, None),
])
def test_the_day_is_read_where_the_text_gives_it(eyes, line, first, last):
    got = _held(eyes, details=f"<p>{LONG}</p><p>{line}</p>")
    assert (str(got.get("startDate") or "")[:10] or None, str(got.get("endDate") or "")[:10] or None) == (first, last)


def test_the_day_the_page_went_up_does_not_come_back_from_the_list(eyes, monkeypatch):
    up = "2026-12-04T15:54:27+00:00"
    rec = {"start_date": REG["start_regn_dt"], "end_date": REG["end_regn_dt"], "reg": REG, "festival": {"start_date": up, "end_date": "2027-02-28T18:00:00+00:00"}}
    monkeypatch.setattr("brabble.engine.learn.detail_object", lambda *a: rec)
    got = eyes.detail({"detail": {"access": "api", "columns": {}}}, {"name": "Oak Hack", "url": URL, "startDate": up}, {})[0]
    assert got["date_status"] == "not_stated" and "startDate" in got["_sure"] and "startDate" not in got


def test_the_whole_address_is_kept_not_only_its_city():
    o = {"addr": {"address": "IIT Kanpur", "city": "Kalyanpur", "state": "Uttar Pradesh"}}
    assert facts.place(o, "addr.city", "Kalyanpur") == "IIT Kanpur, Kalyanpur, Uttar Pradesh"
    assert facts.place({"addr": {"address": "Main hall, Kalyanpur", "city": "Kalyanpur", "state": None}}, "addr.city", "Kalyanpur") == "Main hall, Kalyanpur"


def test_a_year_of_two_digits_is_read_and_nothing_else_is_taken_for_one(eyes):
    from brabble.engine import meaning
    said = lambda t: [meaning.spelled(t, m) for m in meaning.DAY_SPOT.finditer(t)]      # noqa: E731
    assert said("20 Jan 27, 11:59 PM IST Registration Deadline") == ["20 Jan 2027, 11:59 PM IST"]
    assert said("28 Jan 27") == ["28 Jan 2027"] and said("January 28, 2027") == ["January 28, 2027"] and said("Jan 28") == ["Jan 28"]
    assert "20" not in said("on 5 Jan 30 teams")[0]
    root = signup.parse("<html><body><p>20 Jan 27, 11:59 PM IST Registration Deadline</p></body></html>")
    read = lambda s: eyes.sem.value(signup.CLOSES, signup.CLOSES, s, eyes.ctx(URL))      # noqa: E731
    assert signup.closes(root, "", read)[0].startswith("2027-01-20")


def test_a_gift_is_not_a_cash_prize(eyes):
    from brabble.engine import records as R
    prizes = [{"cash": 45000, "currencyCode": "INR", "prize_type": "kind"}, {"cash": 5000, "currencyCode": "INR", "prize_type": "cash"}]
    assert R.flatten({"prizes": prizes})["prizes[].cash"] == ["INR 5000"]
    assert "prizes[].cash" not in R.flatten({"prizes": prizes[:1]})
    say = facts.said_as(eyes.p)["prize_pool"]
    assert facts.amount_said(say, ["Prizes worth ₹ 75,000", "Prize in kind"]) == (None, None)


def test_a_day_not_announced_is_said_so_and_can_be_listed(eyes, monkeypatch):
    from brabble.engine import admit
    reg = {"start_regn_dt": "2026-12-13T11:00:00+05:30", "end_regn_dt": "2027-01-20T23:59:00+05:30"}
    rec = {"title": "Oak Hackathon 2027", "start_date": reg["start_regn_dt"], "end_date": reg["end_regn_dt"], "reg": reg}
    monkeypatch.setattr("brabble.engine.learn.detail_object", lambda *a: rec)
    cols = {k: {"col": c, "score": 1.0, "transform": None} for k, c in (("startDate", "start_date"), ("endDate", "end_date"), ("registration_deadline", "reg.end_regn_dt"))}
    plan = {"detail": {"access": "api", "columns": cols}}
    got, _, _ = eyes.detail(plan, {"name": "Oak Hackathon 2027", "url": URL}, {})
    got.pop("_sure")
    assert "startDate" not in got and "endDate" not in got and got["date_status"] == "not_stated" and got["registration_deadline"].startswith("2027-01-20")
    c = {"name": "Oak Hackathon 2027", "url": URL, "registration_url": URL, "location": "Oak Hall", "organizer": "Oak Club", "description": LONG, **got}
    assert admit.judge(eyes.p, c, []) == [] and admit.sound(eyes.p, c)
    assert "no startDate" in admit.judge(eyes.p, {k: v for k, v in c.items() if k != "date_status"}, [])
    assert "no registration_deadline" in admit.judge(eyes.p, {k: v for k, v in c.items() if k != "registration_deadline"}, [])
    known, _, _ = eyes.detail(plan, {"name": "Oak Hackathon 2027", "url": URL, "startDate": "2027-02-01"}, {})
    assert "date_status" not in known


def test_what_the_detail_knows_better_overrules_the_list(eyes, monkeypatch):
    from brabble.engine.learn import SURE
    reg = {"start_regn_dt": "2026-10-01T10:00:00+05:30", "end_regn_dt": "2026-12-31T10:00:00+05:30"}
    rec = {"title": "Oak Hack", "start_date": reg["start_regn_dt"], "end_date": reg["end_regn_dt"], "reg": reg, "addr": {"address": "IIT Kanpur", "city": "Kalyanpur"},
           "festival": {"start_date": "2027-01-28 00:00:00+05:30", "end_date": "2027-01-31 23:59:00+05:30"}}
    monkeypatch.setattr("brabble.engine.learn.detail_object", lambda *a: rec)
    plan = {"detail": {"access": "api", "columns": {"location": {"col": "addr.city", "score": 1.0, "transform": None}}}}
    on_list = {"name": "Oak Hack", "url": URL, "endDate": "2026-12-31T04:30:00+00:00", "location": "Kalyanpur"}
    assert eyes.detail(plan, on_list, {})[0][SURE] == ["endDate", "location", "startDate"]
    rec.pop("festival")
    got = eyes.detail(plan, on_list, {})[0]
    assert "endDate" in got[SURE] and "endDate" not in got and got["date_status"] == "not_stated"


def test_a_host_can_take_a_few_at_once_until_it_says_it_is_too_much():
    import threading
    import time
    from brabble.engine.fetch import HostLimiter
    lim, out, most = HostLimiter(at_once={"big.example": 3}), [0], [0]
    lock = threading.Lock()

    def ask(host):
        with lim.one(host):
            with lock:
                out[0] += 1
                most[0] = max(most[0], out[0])
            time.sleep(0.03)
            with lock:
                out[0] -= 1

    def peak(host):
        most[0] = 0
        ts = [threading.Thread(target=ask, args=(host,)) for _ in range(9)]
        [t.start() for t in ts], [t.join() for t in ts]
        return most[0]
    assert peak("small.example") == 1 and peak("big.example") == 3 and lim.lanes("www.big.example") == 3
    lim.overloaded("big.example")
    assert peak("big.example") == 1


@pytest.mark.parametrize("text,want", [
    ("Event dates: TBA", {"date_status"}),
    ("The dates will be announced soon.", {"date_status"}),
    ("The prize pool will be revealed soon.", {"prize_status"}),
    ("Prizes: To be announced", {"prize_status"}),
    ("Registration deadline: TBD", {"deadline_status"}),
    ("Registrations will open soon.", {"deadline_status"}),
    ("The registration deadline is yet to be announced.", {"deadline_status"}),
    ("Results will be announced on 5 January.", set()),
    ("Winners will be announced at the prize ceremony.", set()),
    ("The dates have been announced.", set()),
    ("Round 2 dates will be announced to shortlisted teams.", set()),
    ("The submission deadline will be announced later.", set()),
    ("The problem statement will be revealed on the day.", set()),
    ("Registration is open. Prizes worth 50,000 to be won.", set()),
    ("Venue: TBA", set()),
])
def test_not_announced_only_where_the_page_says_so(eyes, text, want):
    assert set(facts.statuses(eyes.p, [text], {})[0]) == want


def test_a_promise_is_dropped_once_the_fact_is_there(eyes):
    assert facts.statuses(eyes.p, ["Event dates: TBA"], {"startDate": "2027-01-05"})[0] == {}


def test_a_sentence_puts_it_on_a_day(eyes):
    got = _held(eyes, details=f"<p>{LONG}</p><p>Online Workshop on 2nd Jan, 2027 ( 5PM - 6PM) - Webinar Link will be shared over mail</p>")
    assert got.get("startDate", "")[:10] == "2027-01-02"


def test_a_closing_date_may_be_missing_only_when_promised(eyes):
    from brabble.engine import admit
    c = {"name": "Oak Hackathon 2027", "url": URL, "registration_url": URL, "location": "Oak Hall", "organizer": "Oak Club", "description": LONG, "startDate": "2027-02-01"}
    assert "no registration_deadline" in admit.judge(eyes.p, c, [])
    assert admit.judge(eyes.p, {**c, "deadline_status": "not_announced"}, []) == []
