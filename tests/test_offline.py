"""Settings from the environment, saved announcements, and the kept snapshots."""
import json
import os
from pathlib import Path

import pytest

from brabble import config
from brabble.engine.saved import load

ROOT = Path(__file__).resolve().parent.parent


def test_config(tmp_path, monkeypatch):
    assert config.product_token("TestBot") == "testbot"
    assert config.product_token("Brabble-Reader2") == "brabble-reader"
    env = tmp_path / ".env"
    env.write_text('# c\nBRABBLE_TEST_KEY="quoted value"\nexport BRABBLE_TEST_OTHER=plain\n')
    for k in ("BRABBLE_TEST_KEY", "BRABBLE_TEST_OTHER"):
        monkeypatch.setenv(k, "x")          # so that both are taken away again afterwards
        monkeypatch.delenv(k)
    config.load_env(env)
    assert os.environ.pop("BRABBLE_TEST_KEY") == "quoted value" and os.environ.pop("BRABBLE_TEST_OTHER") == "plain"


@pytest.mark.parametrize("name", ["Bingbot", "Googlebot/2.1", "LinkedInBot", "OAI-SearchBot"])
def test_a_known_crawlers_name_is_refused(name, monkeypatch):
    monkeypatch.setenv("AGENT_NAME", name)
    with pytest.raises(SystemExit):
        config.agent_name()


def test_saved_announcements_are_read():
    at = ROOT / "tests" / "fixtures"
    mail, lines, feed = (list(load(at / n)) for n in ("example.eml", "examples.jsonl", "feed.xml"))
    assert [(x["title"], x["source"]) for x in mail] == [("Community Hackathon", "https://example.org/build"), ("Example Design Challenge", "https://example.org/second")]
    assert "Register by 9 January 2027" in mail[0]["text"] and len(lines) == 3
    assert feed == [{"title": "Sample Hackathon", "source": "https://example.org/sample", "text": "Virtual event. Register by 18 Jan 2027. Submit by 22 Jan 2027."}]


def test_snapshots():
    snap = ROOT / "data" / "snapshots"
    assert len(json.loads((snap / "remote_hackathons.json").read_text(encoding="utf8"))) == 19
    assert len(json.loads((snap / "Brabble-Opportunities.json").read_text(encoding="utf8"))["events"]) == 23
