"""A harvest that is cut off goes on where it was, and asks for nothing twice."""
import signal
import subprocess
import sys
import time
from datetime import timedelta
from pathlib import Path

import pytest

from brabble.engine.fetch import FetchResult
from brabble.engine.runs import Busy, Journal, alone
from brabble.engine.crawler import Crawler
from brabble.engine.sites import Sites
from brabble.engine.store import Store
from test_learn import NOW, fetcher, profile, web  # noqa: F401 - fixtures

HERE = Path(__file__).resolve().parent
SLOW = """
import sys, time
sys.path[:0] = [{src!r}, {here!r}]
from brabble.engine import sites
from brabble.engine.fetch import HttpFetcher
from brabble.engine.profile import load_profile
from brabble.engine.store import Store
real = sites.ingest
def slow(*a, **k):
    time.sleep(.15)
    return real(*a, **k)
sites.ingest = slow
sites.Sites(Store({db!r}), HttpFetcher(name="TestBot"), out=lambda m: None).harvest(load_profile({profile!r}))
"""


def test_a_killed_harvest_goes_on_where_it_was(web, profile, fetcher, db_url):  # noqa: F811
    store = Store(db_url)
    store.init()
    said = []
    s = Sites(store, fetcher, out=said.append)
    assert s.learn(profile, [web.base + "/plain/hackathons"]) == {"learned": 1}
    p = subprocess.Popen([sys.executable, "-c", SLOW.format(src=str(HERE.parent / "src"), here=str(HERE), db=db_url, profile=str(profile.path))])
    count = lambda q: store.connect().execute(q).fetchone()["n"]      # noqa: E731
    until = time.monotonic() + 40
    while count("SELECT count(*) AS n FROM run_done WHERE key LIKE 'site:%'") < 6 and time.monotonic() < until:
        time.sleep(.05)
    p.send_signal(signal.SIGKILL)
    p.wait()
    before = count("SELECT count(*) AS n FROM run_done WHERE key LIKE 'site:%'")
    assert 6 <= before < 25 and count("SELECT count(*) AS n FROM runs WHERE status='running'") == 1
    web.hits.clear()
    got = s.harvest(profile)
    assert any("going on with run" in m for m in said)
    assert got["new_entities"] == 25 - before                                   # only what was missing
    assert not any("/plain/hackathons" in u and "/plain/hackathons/" not in u for u, _ in web.hits)      # the list was not read again
    assert count("SELECT count(*) AS n FROM entities") == 25 and count("SELECT count(*) AS n FROM runs") == 1
    assert count("SELECT count(*) AS n FROM run_done") == 0 == count("SELECT count(*) AS n FROM run_lists")


def test_one_harvest_of_a_profile_at_a_time(profile, db_url):  # noqa: F811
    store = Store(db_url)
    store.init()
    with store.connect() as a, store.connect() as b:
        with alone(a, profile, "harvest"):
            with pytest.raises(Busy), alone(b, profile, "harvest"):
                pass
            with alone(b, profile, "crawl"):
                pass
        with alone(b, profile, "harvest"):
            pass


def test_an_old_or_other_run_is_not_taken_over(profile, db_url):  # noqa: F811
    store = Store(db_url)
    store.init()
    with store.connect() as c:
        c.autocommit = True
        a = Journal.begin(store, c, profile, "harvest", NOW, {"only": []})
        assert Journal.begin(store, c, profile, "harvest", NOW + timedelta(hours=1), {"only": []}).run_id == a.run_id
        b = Journal.begin(store, c, profile, "harvest", NOW + timedelta(hours=1), {"only": ["x"]})
        assert b.run_id != a.run_id
        assert Journal.begin(store, c, profile, "harvest", NOW + timedelta(hours=20), {"only": ["x"]}).run_id != b.run_id


def test_a_site_that_does_not_answer_is_left_alone():
    class Dead:
        limiter, asked = None, 0

        def fetch(self, url, etag=None, last_modified=None):
            if "good" in url:
                return FetchResult(url=url, status=200, body=b"x")
            self.asked += 1
            return FetchResult(url=url, error="Timeout: no answer")
    dead = Dead()
    s = Crawler(dead, give_up_after=3)
    for i in range(10):
        assert s.fetch(f"https://dead.example/{i}").error
        assert s.fetch(f"https://good.example/{i}").ok
    assert dead.asked == 3 and s.stats["sites_given_up"] == 1 and s.stats["not_asked"] == 7
