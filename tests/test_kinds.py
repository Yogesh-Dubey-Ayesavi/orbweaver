"""Which events belong, told by meaning. Needs the sentence model; skipped where it cannot run."""
from pathlib import Path

import pytest

from brabble.engine import kinds
from brabble.engine.cli import resolve_profiles
from brabble.engine.profile import load_profile

ROOT = Path(__file__).resolve().parent.parent
pytest.importorskip("onnxruntime")
if not (kinds.MODEL / "model.onnx").is_file():
    pytest.skip("the sentence model is not here yet", allow_module_level=True)


@pytest.fixture(scope="module")
def eyes():
    return kinds.of(load_profile(ROOT / "profiles" / "public_events.yaml"))


@pytest.mark.parametrize("name", ["Hyderabad Startup Summit 2027", "Founders Dinner Mumbai", "Startup Pitch Night Delhi", "Generative AI Summit Bangalore",
                                  "Azure User Group Mumbai", "CFO Roundtable Mumbai", "Job Fair Bengaluru", "Growth Marketing Meetup", "Climate Action Conference"])
def test_what_is_asked_for_is_kept(eyes, name):
    assert eyes.tell({"name": name})[0] and eyes.clear_no([name]) == [False]


@pytest.mark.parametrize("name", ["HackMIT Hackathon", "Coding Contest Finals", "B-Plan Case Competition", "Arijit Singh Live in Concert", "New Year Bash 2027",
                                  "Himalayan Trek Weekend", "Speed Dating Bangalore", "Pottery for Beginners"])
def test_what_is_not_asked_for_is_turned_away(eyes, name):
    assert eyes.tell({"name": name}) == (None, kinds.NOT)


def test_a_text_is_read_once(eyes, monkeypatch):
    eyes.tell({"name": "Seed Investors Meetup"})
    monkeypatch.setattr(kinds.Reader.get(eyes.p), "points", lambda texts: pytest.fail("read again"))
    eyes.tell({"name": "Seed Investors Meetup"})


def test_every_kind_is_described():
    p = load_profile(ROOT / "profiles" / "public_events.yaml")
    assert len(kinds.of(p).names) == 50 and "extends" not in p.path.read_text()


def test_every_file_beside_the_profiles_is_a_profile():
    assert "public_events" in [p.name for p in resolve_profiles([], True)]     # `--all` stops at a file that is not one


def test_a_vote_changes_what_is_let_in(tmp_path):
    (tmp_path / "kinds").mkdir()
    for f in ("public_events.yaml", "kinds/event_types.yaml", "kinds/event_examples.jsonl"):
        (tmp_path / f).write_text((ROOT / "profiles" / f).read_text())
    p = load_profile(tmp_path / "public_events.yaml")
    e = {"name": "ProductTank Delhi"}
    assert kinds.of(p).tell(e)[0] is None
    assert kinds.teach(p, [(e, True)]) == 1 and kinds.teach(p, [(e, True)]) == 0
    assert kinds.of(p).tell(e)[0]
    assert kinds.of(p).tell({"name": "ProductTank Mumbai"})[0]                 # and what is like it
    assert kinds.teach(p, [(e, False)]) == 1 and kinds.of(p).tell(e)[0] is None      # the latest word counts


def test_votes_are_read_from_a_sheet(tmp_path):
    (tmp_path / "s.csv").write_text("Name,Event link,Vote\nA,https://a.example/1,up\nB,https://a.example/2,\nC,https://a.example/3,Down\n")
    assert kinds.votes(tmp_path / "s.csv") == {"https://a.example/1": True, "https://a.example/3": False}
