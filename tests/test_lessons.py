"""Corrections teach: a value read from the wrong place, a choice, a record that does not belong."""
import json

import pytest
import yaml
from engine_support import FixtureFetcher, databases, new_database

from brabble.engine import kinds
from orbweaver import Orbweaver, RecipeError
from orbweaver.trace import best_place

pytest.importorskip("onnxruntime")
if not (kinds.MODEL / "model.onnx").is_file():
    pytest.skip("the sentence model is not here yet", allow_module_level=True)

RECIPE = """
name: things
find: Things for the home that are on sale.
sources: [https://shop.example/sale]
schema:
  type: object
  required: [name]
  properties:
    name: {type: string, description: What it is called}
    price: {type: string, format: money, description: What it costs}
    maker: {type: string, description: The company behind it}
    category: {type: string, enum: [Kitchen, Garden, Electronics], description: What part of the shop it is in}
"""
GOODS = {"Kitchen": ["Cast iron frying pan", "Bread knife", "Ceramic baking dish", "Wooden chopping board", "Steel saucepan", "Salad bowl", "Espresso cups"],
         "Garden": ["Pruning shears", "Garden hose", "Tulip bulbs", "Lawn rake", "Watering can", "Compost bin", "Plant pots"],
         "Electronics": ["Bluetooth headphones", "USB charger", "Wireless mouse", "Laptop stand with hub", "HDMI cable", "Portable speaker", "Mechanical keyboard"]}
ALL = [(n, c) for t in zip(*GOODS.values()) for n, c in zip(t, GOODS)]
link = lambda i: f"https://shop.example/item/thing-{i}"      # noqa: E731


def shop(extra=(), detail="Brought to you by"):
    f, items = FixtureFetcher(), [*ALL, *extra]
    f.set("https://shop.example/sale", "<html><title>Sale</title><body><h1>Sale</h1><ul>" + "".join(
        f'<li class="item"><h3 class="name"><a href="/item/thing-{i}">{n}</a></h3><span class="price">${i + 50}.00</span><span class="now">${i + 20}.00</span></li>' for i, (n, _) in enumerate(items)) + "</ul></body></html>")
    for i, (n, _) in enumerate(items):
        f.set(link(i), f"<html><title>{n}</title><body><h1>{n}</h1><p>In stock.</p><p>{detail}: Firm {i}</p></body></html>")
    return f


@pytest.fixture(scope="module")
def admin():
    with databases() as url:
        yield url


@pytest.fixture
def orb(admin, tmp_path):
    made = []

    def make(web=None, recipe=RECIPE, db=new_database(admin)):
        (tmp_path / "things.yaml").write_text(recipe)
        made.append(Orbweaver(tmp_path / "things.yaml", db, web=web or shop()))
        return made[-1]
    yield make
    for o in made:
        o.close()


def correct(path, change):
    rows = yaml.safe_load(path.read_text())
    out = [r for r in rows if change(r, int(r["url"].rsplit("-", 1)[1])) is not False]
    path.write_text(yaml.safe_dump(out, sort_keys=False))


def by_number(o):
    return {int(r["url"].rsplit("-", 1)[1]): r for r in o.records()}


def test_one_wrong_field_is_put_right_everywhere_and_the_others_are_left_alone(orb, tmp_path):
    o = orb()
    o.run()
    assert {r["price"] for r in o.records()} == {f"USD {i + 50}" for i in range(21)} and all(r["maker"] is None for r in o.records())
    path = o.snapshot()
    assert path == tmp_path / "things.snapshot.yaml" and "write the right one" in path.read_text()

    def change(r, i):
        r.update(price=f"${i + 20}", maker=f"Firm {i}")
        return i < 6                                 # only six were checked
    correct(path, change)
    with pytest.raises(RecipeError, match="not learned yet"):
        o.snapshot()
    got = o.learn()
    assert got["records"] == got["corrected"] == 6
    price, maker = got["properties"]["price"], got["properties"]["maker"]
    assert (price["checked"], price["right_before"], price["right_after"]) == (6, 0, 6) and "now" in price["note"] and "list" in price["note"]
    assert maker["right_after"] == 6 and "brought to you by" in maker["note"]
    assert "name" not in got["properties"]                                     # nothing was wrong with it
    r = by_number(o)
    assert r[3]["price"] == "USD 23" and r[9]["price"] == "USD 59"          # the corrected ones at once, the others at the next run
    o.run()
    r = by_number(o)
    assert all(r[i]["price"] == f"USD {i + 20}" and r[i]["maker"] == f"Firm {i}" for i in range(21))
    assert o._changed(o._corrected(path), {}) == {}
    assert o.snapshot(limit=3) == path                                         # learned: a new one may be written
    assert orb(db=o._database).preview(limit=20)["records"][19]["price"] == "USD 39"            # whoever has the learned file starts from it


def test_a_choice_is_learned_from_examples_and_says_how_sure_it_is(orb):
    o = orb()
    o.run()
    path = o.snapshot()
    correct(path, lambda r, i: r.update(category=ALL[i][1]) if i < 12 else False)
    got = o.learn()["properties"]["category"]
    assert got["checked"] == 12 and got["right_before"] == 0 and got["right_after"] >= 10, got
    r = by_number(o)
    assert all(r[i]["category"] == ALL[i][1] for i in range(12))
    assert sum(r[i]["category"] == ALL[i][1] for i in range(12, 21)) >= 8       # these it was never told
    before = {i: x["category"] for i, x in r.items()}
    path = o.snapshot()
    correct(path, lambda r, i: r.update(category="Garden") if i == 20 else (False if i > 11 else None))          # one more wrong one
    o.learn()
    r = by_number(o)
    assert r[20]["category"] == "Garden" and sum(r[i]["category"] == before[i] for i in range(20)) >= 19


def test_a_code_no_one_would_take_for_a_value_is_one_when_a_person_says_so(orb):
    w = shop()
    for i in range(21):
        w.edit(link(i), "<p>In stock.</p>", f"<table><tr><th>UPC</th><td>a897fe39b10536{i:02}</td></tr></table>")
    o = orb(w, RECIPE.replace("    category:", "    code: {type: string, description: The number the shop files it under}\n    category:"))
    o.run()
    correct(o.snapshot(), lambda r, i: r.update(code=f"a897fe39b10536{i:02}") if i < 4 else False)
    assert o.learn()["properties"]["code"]["right_after"] == 4
    o.run()
    assert all(r["code"] == f"a897fe39b10536{i:02}" for i, r in by_number(o).items())


def test_with_too_few_examples_a_choice_is_not_guessed(orb):
    o = orb()
    o.run()
    correct(o.snapshot(), lambda r, i: r.update(category=ALL[i][1]) if i < 3 else False)
    got = o.learn()["properties"]["category"]
    assert "needs at least 3" in got["note"] and [i for i, r in sorted(by_number(o).items()) if r["category"]] == [0, 1, 2]


def test_what_does_not_belong_teaches_the_filter_without_a_skip_list(orb):
    jobs = [("Hiring: warehouse worker, full time", ""), ("Hiring: shop assistant, part time", ""), ("Hiring: delivery driver, full time", "")]
    o = orb(shop(jobs))
    o.run()
    assert len(o.records()) == 24
    correct(o.snapshot(), lambda r, i: r.update(wanted=False) if i in (21, 22) else None if i < 12 else False)
    assert o.learn()["wanted"] == {"corrected": 2, "taken_off": 3, "let_in": 0}
    assert set(by_number(o)) == set(range(21))                      # the third was never named
    path = o.snapshot()
    correct(path, lambda r, i: r.update(wanted=True) if i == 23 else None)
    o.learn()
    assert 23 in by_number(o)                                       # a person's word on one record stands


def test_examples_written_by_hand_teach_before_anything_was_collected(orb, tmp_path):
    (tmp_path / "ex.yaml").write_text(yaml.safe_dump([{"url": link(i), "name": ALL[i][0], "price": f"USD {i + 20}", "category": ALL[i][1]} for i in range(9)]
                                                     + [{"url": "https://other.example/1", "name": "Soup ladle", "category": "Kitchen"}]))
    o = orb()
    got = o.learn(tmp_path / "ex.yaml")
    assert got["not_on_the_sources"] == ["https://other.example/1"] and "now" in got["properties"]["price"]["note"]
    o.run()
    r = by_number(o)
    assert r[15]["price"] == "USD 35" and sum(x["category"] == ALL[i][1] for i, x in r.items()) >= 19


def test_a_correction_holds_only_while_the_site_says_the_same(orb):
    w = shop()
    o = orb(w)
    o.run()
    correct(o.snapshot(), lambda r, i: r.update(price="USD 7") if i == 4 else False)          # stands nowhere on the page
    got = o.learn()["properties"]["price"]
    assert "only the corrected records" in got["note"]
    o.run()
    assert by_number(o)[4]["price"] == "USD 7"
    w.edit("https://shop.example/sale", "$54.00", "$44.00")
    o.run()
    assert by_number(o)[4]["price"] == "USD 44"


def test_mistakes_in_the_file_are_named(orb):
    o = orb()
    with pytest.raises(RecipeError, match="run the recipe first"):
        o.snapshot()
    o.run()
    correct(o.snapshot(), lambda r, i: r.update(category="Toys", colour="red") if i == 1 else r.update(price="cheap") if i == 2 else None)
    with pytest.raises(RecipeError) as e:
        o.learn()
    said = str(e.value)
    assert "one of Kitchen, Garden" in said and "'colour' is not a property" in said and "price: 'cheap'" in said
    assert not o.profile.lessons.path.is_file()


def test_a_place_must_be_right_nearly_always():
    right = {str(i): i for i in range(10)}
    places = {str(i): {("list", "a"): i, ("list", "b"): i if i < 8 else 0, ("label", "a"): i} for i in range(10)}
    assert best_place(right, places) == (("list", "a"), 10, 10)
    assert best_place({"1": 1, "2": 2}, {"1": {("list", "a"): 1}, "2": {("list", "a"): 5}}) is None


def test_what_was_learned_is_one_file_to_keep(orb):
    o = orb()
    o.run()
    correct(o.snapshot(), lambda r, i: r.update(price=f"USD {i + 20}") if i < 4 else False)
    o.learn()
    d = json.loads(o.profile.lessons.path.read_text())
    assert set(d) == {"records", "places", "choices"} and d["places"]["price"]["use"]
    o.profile.lessons.path.unlink()
    assert orb(db=o._database).profile.settle is None
