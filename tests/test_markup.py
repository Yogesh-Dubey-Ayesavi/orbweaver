"""What schema.org markup gives beyond the basic facts, and which of several records a page is about."""
import json
from datetime import datetime, timezone

import pytest

from brabble import ROOT
from brabble.engine.explore import NAMED
from brabble.engine.learn import Site, marked_up, page_facts
from brabble.engine.profile import load_profile

NOW = datetime(2026, 12, 25, tzinfo=timezone.utc)
URL = "https://x.example/e/1"


@pytest.fixture(scope="module")
def s():
    return Site(load_profile(ROOT / "profiles" / "public_events.yaml"), None, NOW)


def page(*nodes, h1="Jazz Night", title="Jazz Night | X", body="", raw=None):
    ld = raw if raw is not None else json.dumps(list(nodes))
    return f"<html><head><title>{title}</title><script type='application/ld+json'>{ld}</script></head><body><h1>{h1}</h1>{body}</body></html>".encode()


def event(**more):
    return {"@context": "https://schema.org", "@type": "MusicEvent", "name": "Jazz Night", "url": URL, "startDate": "2027-01-10T19:00:00+05:30", **more}


def test_rich_properties_are_kept_whole(s):
    got, _ = marked_up(s, page(event(
        performer=[{"@type": "Person", "name": "A"}, {"@type": "Person", "name": "B"}], doorTime="2027-01-10T18:00:00+05:30", typicalAgeRange="18+",
        image={"@type": "ImageObject", "url": "https://x.example/a.jpg"}, eventStatus="https://schema.org/EventScheduled", keywords="jazz, live",
        location={"@type": "Place", "name": "Hall", "address": {"@type": "PostalAddress", "addressLocality": "Pune"}, "geo": {"@type": "GeoCoordinates", "latitude": 18.5, "longitude": 73.8}})), URL, "Jazz Night")
    assert [p["name"] for p in got["performer"]] == ["A", "B"]
    assert got["additionalType"] == "MusicEvent" and got["eventStatus"] == "EventScheduled" and got["typicalAgeRange"] == "18+"
    assert got["image"] == "https://x.example/a.jpg" and got["keywords"] == ["jazz", "live"]
    assert got["location"]["geo"]["latitude"] == 18.5 and got["doorTime"].startswith("2027-01-10T12:30")
    assert not s.p.schema.validate(got)


def test_every_ticket_is_kept_and_the_cheapest_is_the_fee(s):
    got, _ = marked_up(s, page(event(offers={"@type": "AggregateOffer", "lowPrice": 499, "priceCurrency": "INR", "offers": [
        {"@type": "Offer", "name": "VIP", "price": "1999", "priceCurrency": "INR"}, {"@type": "Offer", "name": "Early", "price": "499", "priceCurrency": "INR"}]})), URL, "Jazz Night")
    assert [o["name"] for o in got["offers"]] == ["Early", "VIP"] and got["entry_fee"] == "INR 499"


def test_an_offer_without_a_price_is_no_fee(s):
    got, _ = marked_up(s, page(event(offers={"@type": "Offer", "priceCurrency": "USD", "url": URL})), URL, "Jazz Night")
    assert "entry_fee" not in got


@pytest.mark.parametrize("place, mode", [
    ([{"@type": "VirtualLocation", "url": URL}, {"@type": "Place", "name": "Hall"}], "hybrid"),
    ({"@type": "VirtualLocation", "url": URL}, "remote"), ({"@type": "Place", "name": "Hall"}, None)])
def test_kinds_of_place_say_how_one_attends(s, place, mode):
    got, _ = marked_up(s, page(event(location=place)), URL, "Jazz Night")
    assert got.get("participation_mode") == mode
    assert mode != "hybrid" or got["location"]["name"] == "Hall"


def test_a_page_with_others_beside_it_is_about_its_heading(s):
    other = event(name="Rock Night", url="https://x.example/e/2", startDate="2027-02-01")
    assert page_facts(s, page(other, event()), URL)[0]["startDate"].startswith("2027-01-10")
    assert "startDate" not in page_facts(s, page(other, event(), h1="Concerts in Pune", title="Concerts in Pune"), "https://x.example/pune")[0]


def test_markup_about_another_name_is_not_taken(s):
    assert marked_up(s, page(event()), URL, "Annual Robotics Summit") == ({}, {})


def test_markup_broken_by_its_description_is_read(s):
    raw = '{"@context":"https://schema.org","@type":"Event","name":"Jazz Night","startDate":"2027-01-10","description":"<p class="x">Come</p>\n<b>all</b>","url":"' + URL + '"}'
    assert marked_up(s, page(raw=raw), URL, "Jazz Night")[0]["startDate"] == "2027-01-10"


def test_a_login_box_is_not_the_name(s):
    got, _ = page_facts(s, page(raw="{}", h1="Classic login", title="Cloud Conference 2027: Call for Speakers", body="<h4>Cloud Conference 2027</h4><p>Event date: 10 Jan 2027</p><p>Venue: Hall One</p>"), URL)
    assert got["name"] == "Cloud Conference 2027"


def test_app_state_does_not_pass_for_markup(s):
    from brabble.engine.records import match_columns
    rows = [{"title": f"Event {i}", "url": f"https://x.example/{i}", "start_date": "2027-01-1%d" % i, "duration": 40 + i, "image": "https://x.example/i.jpg"} for i in range(5)]
    assert not {"duration", "image"} & set(match_columns(rows, s.sem, s.ctx(URL), URL))


def test_named_addresses_come_before_guessed_ones():
    assert NAMED > 4


@pytest.mark.parametrize("a, b, apart", [
    (("2027-03-18T19:00:00", "https://x.example/1"), ("2027-03-19T19:00:00", "https://x.example/2"), True),        # two nights
    (("2027-03-18T14:00:00", "https://x.example/1"), ("2027-03-18T18:00:00", "https://x.example/2"), True),        # matinee and evening
    (("2027-03-18", "https://x.example/1"), ("2027-03-25", "https://x.example/2"), True),                          # weekly
    (("2027-03-18", "https://x.example/1"), ("2027-03-25", "https://x.example/1"), False),                         # moved
    (("2027-03-18T19:00:00+00:00", "https://x.example/1"), ("2027-03-19T00:30:00+00:00", "https://y.example/2"), False),      # a zone misread
    (("2027-03-18T18:30:00+00:00", "https://x.example/1"), ("2027-03-19", "https://y.example/2"), False),          # midnight in India
    (("2027-03-18T19:00:00", "https://x.example/1"), ("2027-03-19", "https://y.example/2"), True)])
def test_showings_are_kept_apart(s, a, b, apart):
    from brabble.engine import match
    a, b = ({"name": "Jazz Night", "startDate": d, "url": u, "location": "Hall One, Pune"} for d, u in (a, b))
    assert match.other_time(a, b) is apart
    assert (match.decide(s.p, a, b)[0] == "merge") is not apart
