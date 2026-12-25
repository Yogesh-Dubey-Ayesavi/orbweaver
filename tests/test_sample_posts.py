"""Run every bundled sample post through the collector and check the result.

    python tests/test_sample_posts.py

Offline: reads the sample .eml, .jsonl and feed .xml files, makes no requests.
"""
import json
import os
import subprocess
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
FIXTURES = ROOT / "tests" / "fixtures"

# title -> (mode, ordered date roles) expected for each sample post
EXPECTED = {
    "Community Hackathon": ("online signal", ["registration"]),
    "Example Design Challenge": ("physical signal", ["submit"]),
    "Asia Hackathon 2027": ("online signal", ["unknown"]),
    "Overclock 2027": ("mixed or travel risk", []),
    "AI Vibecoding Hackathon 2027": ("online signal", ["start", "idea", "submit", "results"]),
    "Sample Hackathon": ("online signal", ["registration", "submit"]),
}


def main():
    env = dict(os.environ, AGENT_NAME="TestBot")  # sample parsing must not depend on .env
    with tempfile.TemporaryDirectory() as tmp:
        out = Path(tmp) / "samples.json"
        subprocess.run([sys.executable, "-m", "brabble", "collect", "example.eml", "examples.jsonl", "feed.xml", "--out", str(out)],
                       cwd=FIXTURES, check=True, capture_output=True, text=True, env=env)
        rows = {r["title"]: r for r in json.loads(out.read_text(encoding="utf8"))}
    assert set(rows) == set(EXPECTED), f"unexpected posts: {set(rows) ^ set(EXPECTED)}"
    failed = 0
    for title, (mode, roles) in EXPECTED.items():
        got = (rows[title]["mode"], [d["role"] for d in rows[title]["dates"]])
        ok = got == (mode, roles)
        failed += not ok
        print(("PASS " if ok else "FAIL ") + title, "" if ok else f"expected {(mode, roles)}, got {got}")
    print(f"\n{len(EXPECTED) - failed}/{len(EXPECTED)} sample posts passed.")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
