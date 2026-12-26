"""Recipes, and the interface to program with: any subject, no network."""
import json
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest
import yaml
from engine_support import FixtureFetcher, databases, new_database
from jsonschema import Draft202012Validator

from brabble.engine import fetch
from brabble.engine.crawler import Crawler
from brabble.engine.records import Semantics, html_record_sets, match_columns
from orbweaver import Orbweaver, RecipeError
from orbweaver.recipe import FORMATS, KEYS, build, check

RECIPE = """
name: offers
find: Discounts on software and tools.
sources: [https://deals.example/offers]
schema:
  type: object
  required: [name, saving]
  properties:
    name: {type: string, description: What is being offered}
    saving: {type: string, description: How much is taken off the price}
    price: {type: string, format: money, description: What it costs after the discount}
    ends: {type: string, format: date, description: The last day to claim it}
until: ends
"""


def card(i, ends="", saving="20% off"):
    return (f'<li class="deal"><h3 class="name"><a href="/offers/tool-{i}">Handy Tool {i}</a></h3><p class="saving">{saving}</p>'
            f'<span class="price">${i + 5}.00</span>{f"<time class=ends>{ends}</time>" if ends else ""}</li>')


def web(cards):
    f = FixtureFetcher()
    f.set("https://deals.example/offers", f"<html><head><title>Offers</title></head><body><h1>Offers</h1><ul class='deals'>{''.join(cards)}</ul></body></html>")
    for i in range(30):
        f.set(f"https://deals.example/offers/tool-{i}", f"<html><title>Handy Tool {i}</title><h1>Handy Tool {i}</h1></html>")
    return f


@pytest.fixture(scope="module")
def admin():
    with databases() as url:
        yield url


@pytest.fixture
def db(admin):
    return new_database(admin)


def test_a_recipe_says_all_that_is_wrong_at_once():
    bad = {"name": "Bad Name", "sources": ["ftp://x"], "schema": {"properties": {"price": {"type": "cash", "format": "gold", "is": "x"}, "edition": {"type": "string"}, "at": {"type": "object"}}, "required": ["cost"]}, "until": "price", "colour": 1}
    said = "\n".join(check(bad))
    for part in ("name:", "find:", "sources:", "'name' or 'title'", "price.type: one of", "price.format", "price.is: not a word", "edition: this name is taken", "at: a record is flat", "required: 'cost'", "until:", "colour: not a setting"):
        assert part in said
    with pytest.raises(RecipeError, match="put the sentence in quotes"):
        build("name: a\nfind: b\nsources: [https://a.example/]\nschema:\n  properties:\n    name: {type: string}\n    about: {type: string, description: Its size, weight and colour}\n")
    with pytest.raises(RecipeError, match="not valid YAML"):
        build("name: [\n")


def test_the_schema_can_be_one_an_openapi_file_has_already(tmp_path):
    (tmp_path / "api").mkdir()
    (tmp_path / "api" / "openapi.yaml").write_text(textwrap.dedent("""
        openapi: 3.1.0
        components:
          schemas:
            Level: {type: string, enum: [student, teacher]}
            Offer:
              type: object
              required: [name]
              properties:
                name: {type: string, minLength: 3}
                level: {$ref: "#/components/schemas/Level", description: Who can claim it}
                url: {type: string, format: uri}
    """))
    text = "name: a\nfind: b\nsources: [https://a.example/]\nschema: {$ref: 'api/openapi.yaml#/components/schemas/%s'}\n"
    (tmp_path / "r.yaml").write_text(text % "Offer")
    p = build(tmp_path / "r.yaml")
    assert set(p.schema.props) == {"name", "level", "url"} and p.schema.props["level"].enum == ["student", "teacher"] and p.rules["level"]["means"] == "Who can claim it"
    assert p.schema.validate({"name": "ab"})                   # the schema holds as it is written
    (tmp_path / "r.yaml").write_text(text % "Gone")
    with pytest.raises(RecipeError, match="leads nowhere"):
        build(tmp_path / "r.yaml")


def test_an_editor_is_told_the_same_as_the_program():
    import orbweaver
    told = json.loads((Path(orbweaver.__file__).parent / "recipe.schema.json").read_text())
    assert set(told["properties"]) == KEYS and set(told["$defs"]["property"]["properties"]["format"]["enum"]) == FORMATS
    v = Draft202012Validator(told)
    for f in [*(Path(__file__).parents[1] / "recipes").glob("*.yaml")]:
        r = yaml.safe_load(f.read_text())
        assert not list(v.iter_errors(r)) and check(r) == []
    assert not v.is_valid({**r, "colour": 1}) and not v.is_valid({**r, "schema": {"properties": {"name": {"type": "string", "x-alos": ["a"]}}}})


def test_things_without_a_date_are_kept_and_what_has_ended_is_not(db):
    w = web([card(i) for i in range(6)] + [card(7, "2020-01-01"), card(8, "2099-01-01")])
    with Orbweaver(RECIPE, db, web=w) as o:
        seen = o.preview(limit=20)
        assert seen["status"] == "learned" and seen["found"] == 7, seen["steps"]
        got = o.run()
        assert got["new"] == got["listed"] == 7 and got["problems"] == []
        r = {x["name"]: x for x in o.records()}
        assert "Handy Tool 7" not in r and r["Handy Tool 8"]["ends"] == "2099-01-01"
        assert r["Handy Tool 1"] | {"id": 0, "updated_at": ""} == {
            "id": 0, "name": "Handy Tool 1", "saving": "20% off", "price": "USD 6", "ends": None, "url": "https://deals.example/offers/tool-1", "status": "active",
            "updated_at": "", "sources": ["https://deals.example/offers/tool-1"]}
        assert o.run()["new"] == 0 and len(o.records()) == 7            # again: nothing twice
        assert o.csv().count("\n") == 8


def test_a_record_without_what_is_needed_is_held_with_the_reason(db):
    with Orbweaver(RECIPE, db, web=web([card(i, saving="" if i == 3 else "10% off") for i in range(6)])) as o:
        o.run()
        assert len(o.records()) == 5 and [h["why"] for h in o.held()] == ["no saving"]


def test_a_source_that_gives_nothing_is_named(db):
    f = FixtureFetcher()
    f.set("https://deals.example/offers", "<html><body><p>Nothing today.</p></body></html>")
    with Orbweaver(RECIPE, db, web=f) as o:
        assert o.run()["problems"][0]["source"] == "https://deals.example/offers"


def test_a_site_may_call_a_fact_something_else():
    text = RECIPE.replace("until: ends", "").replace("    price:", "    hours: {type: string, description: When it is open}\n    price:")
    rows = [{"name": f"Shop number {i}", "url": f"https://a.example/{i}", "opening_times": f"9 to {i}", "percent_off": f"{i}0%", "sku": f"x{i}"} for i in range(1, 6)]
    cols = match_columns(rows, Semantics(build(text)))
    assert cols["hours"]["col"] == "opening_times" and not {"percent_off", "sku"} & {c["col"] for c in cols.values()}      # not sure: left out
    cols = match_columns(rows, Semantics(build(text.replace("taken off the price}", "taken off the price, x-also-called: [percent off]}"))))
    assert cols["saving"]["col"] == "percent_off"


def test_skip_and_votes_decide_what_belongs(db, tmp_path):
    cards = [card(i) for i in range(5)] + ['<li class="deal"><h3 class="name"><a href="/offers/tool-9">We are hiring a senior accountant, apply now</a></h3><p class="saving">Full time job</p></li>']
    with Orbweaver(RECIPE + "skip: [A job opening at a company]\n", db, web=web(cards), folder=tmp_path) as o:
        o.run()
        assert {r["name"] for r in o.records()} == {f"Handy Tool {i}" for i in range(5)}
        got = o.vote(down=["https://deals.example/offers/tool-1", "https://nowhere.example/"])
        assert got["learned"] == 1 and got["not_found"] == ["https://nowhere.example/"] and (tmp_path / "offers.votes.jsonl").is_file()
    with Orbweaver(RECIPE, db, web=web(cards)) as o, pytest.raises(RecipeError, match="skip"):
        o.vote(up=["https://deals.example/offers/tool-1"])


def test_a_grid_cut_into_rows_is_one_list_and_a_tooltip_completes_a_name():
    rows = "".join(f'<div class="row" id="places-row-{r}">' + "".join(
        f'<div class="cell"><a href="/p/{r}{c}" title="The Old Lighthouse {r}{c}">The Old Light...</a><p>A fine place to see</p></div>' for c in range(4)) + "</div>" for r in range(1, 4))
    best = max(html_record_sets(f"<html><body><div id='all'>{rows}</div></body></html>", "https://a.example/"), key=lambda x: len(x.rows))
    assert len(best.rows) == 12 and "The Old Lighthouse 10" in best.rows[0].values()


def test_everything_works_from_the_command_too(db, tmp_path, capsys, monkeypatch):
    from orbweaver import cli
    (tmp_path / "offers.yaml").write_text(RECIPE)
    monkeypatch.setattr(cli, "Orbweaver", lambda r, d, **kw: Orbweaver(r, d, web=web([card(i) for i in range(6)]), **kw))

    def say(*a):
        cli.main(["--database", db, a[0], str(tmp_path / "offers.yaml"), *a[1:]])
        return capsys.readouterr().out
    assert say("check").startswith("ok  offers") and '"found": 6' in say("preview") and '"listed": 6' in say("run")
    assert say("records", "--format", "csv").count("\n") == 7 and say("held").strip() == "[]"
    (tmp_path / "offers.yaml").write_text("name: x\n")
    with pytest.raises(SystemExit, match="find: needed"):
        say("check")


def test_robots_are_followed_also_in_the_browser(monkeypatch):
    assert build(RECIPE).crawl["respect_robots"] and not build(RECIPE + "robots: ignore\n").crawl["respect_robots"]
    f = fetch.HttpFetcher(name="TestReader", respect_robots=True)
    monkeypatch.setattr(f, "_robots_allows", lambda url: False)
    c = Crawler(f, browsers=object())
    assert c.fetch("https://a.example/").blocked == c.request("GET", "https://a.example/x").blocked == c.visit("https://a.example/").blocked == "robots"


def test_the_browser_starts_from_a_plain_script(tmp_path):
    (tmp_path / "s.py").write_text(textwrap.dedent("""
        import multiprocessing as mp, os
        from brabble.engine.render import _start
        print("ran")
        p = mp.get_context("spawn").Process(target=os.getpid)
        _start(p); p.join(30)
        print("exit", p.exitcode, __file__[-4:])
    """))
    out = subprocess.run([sys.executable, str(tmp_path / "s.py")], capture_output=True, text=True, timeout=60)
    assert out.stdout == "ran\nexit 0 s.py\n", out.stderr
