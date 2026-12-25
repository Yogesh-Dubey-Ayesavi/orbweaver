"""Offline checks: config, fetcher, CLI wiring, bundled snapshots.

    python tests/test_offline.py      (or: pytest)
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))
os.environ["AGENT_NAME"] = "TestBot"  # tests must not depend on a developer's .env

from brabble import config  # noqa: E402
from brabble.crawl.fetcher import PoliteFetcher  # noqa: E402


def brabble(*args, cwd=ROOT):
    return subprocess.run([sys.executable, "-m", "brabble", *args], cwd=cwd, check=True,
                          capture_output=True, text=True, env=dict(os.environ)).stdout


def test_config():
    assert config.product_token("TestBot") == "testbot"
    assert config.product_token("Brabble-Reader2") == "brabble-reader"
    with tempfile.TemporaryDirectory() as tmp:
        env = Path(tmp) / ".env"
        env.write_text('# c\nBRABBLE_TEST_KEY="quoted value"\nexport OTHER=plain\n')
        os.environ.pop("BRABBLE_TEST_KEY", None)
        config.load_env(env)
        assert os.environ["BRABBLE_TEST_KEY"] == "quoted value" and os.environ["OTHER"] == "plain"
    for bad in ("Bingbot", "Googlebot/2.1", "LinkedInBot", "OAI-SearchBot"):
        os.environ["AGENT_NAME"] = bad
        try:
            config.agent_name()
        except SystemExit:
            continue
        raise AssertionError(bad + " should be refused")
    os.environ["AGENT_NAME"] = "TestBot"


class _Resp:
    def __init__(self, code, body):
        self.status_code, self.content = code, body


class _Session:
    """Records every request. The crawl no longer reads robots.txt, so none should be made."""
    def __init__(self, hits):
        self.hits, self.headers = hits, {}

    def get(self, url, **kw):
        self.hits.append(url)
        return _Resp(200, b"<html><title>Hack</title><body>Hackathon 12 Jan 2027 " + b"x" * 200 + b"</body></html>")


def test_fetch_has_no_robots_gate():
    hits = []
    f = PoliteFetcher(min_delay=0)
    f._session = lambda: _Session(hits)
    row = f.fetch("https://site.example/private/x")
    assert row["status"] == 200 and "_body" in row and "error" not in row
    assert hits == ["https://site.example/private/x"], "only the page itself is requested"


def test_cli_wiring():
    assert "crawl" in brabble("--help")
    brabble("mlh", "--help")
    brabble("listing", "--demo")
    out = brabble("extract", str(ROOT / "tests/fixtures/examples.jsonl"))
    assert len([line for line in out.splitlines() if line.strip()]) == 3


def test_snapshots():
    snap = ROOT / "data" / "snapshots"
    assert len(json.loads((snap / "remote_hackathons.json").read_text(encoding="utf8"))) == 19
    assert len(json.loads((snap / "Brabble-Opportunities.json").read_text(encoding="utf8"))["events"]) == 23


def main():
    for name, fn in sorted(globals().items()):
        if name.startswith("test_"):
            fn()
            print("PASS", name)


if __name__ == "__main__":
    main()
