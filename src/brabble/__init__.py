"""Brabble: a polite event/hackathon crawler for building an opportunities directory."""
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]  # repo root (src layout)

# The vendored Mapsee modules (robots parser, JSON-LD extraction) import each
# other by flat name, so their folder has to be importable.
_VENDOR = str(Path(__file__).resolve().parent / "_vendor" / "mapsee")
if _VENDOR not in sys.path:
    sys.path.insert(0, _VENDOR)
