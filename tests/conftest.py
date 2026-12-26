import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))
os.environ.setdefault("AGENT_NAME", "TestBot")
os.environ["ORBWEAVER_PROXY"] = "none"      # tests must not go through a developer's proxy


@pytest.fixture(scope="session")
def pg_admin():
    from engine_support import databases
    with databases() as url:
        yield url


@pytest.fixture
def db_url(pg_admin):
    from engine_support import new_database
    return new_database(pg_admin)
