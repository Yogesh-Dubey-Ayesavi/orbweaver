#!/usr/bin/env python3
"""Brabble | small, AI-free opportunity discovery pilot (Python 3.12).

    python -m pip install Scrapy==2.20.0
    brabble listing --demo
    brabble listing --kind hackathon https://www.mlh.com/seasons/2027/events > results.jsonl

Provide one or more trusted public HTTPS listing URLs. Each seed host is
allowed for this run. Use --host example.org to add another approved host.
Use --kind event for all supported types or --kind MusicEvent to filter
a particular supported type. Add --upcoming to keep only starts on or
after today's date on the machine running the crawler. Use --follow
to extend the link pattern for an unfamiliar directory. Review a site's
terms before crawling. This is a local CLI for operator-selected sites.

Output is JSON Lines. Separate rows with record=source_candidate (unfetched
external links) from record=event (structured candidates for review).
The directory example illustrates usage and may yield only source links.
No publishing, rendering, calendar imports, inference or database writes.
Dates and URLs are source claims. Never infer a deadline from a start date.
"""
import argparse
import json
import re
import sys
from datetime import date
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urldefrag, urljoin

import scrapy
from scrapy.crawler import CrawlerProcess
from scrapy.http import HtmlResponse

from ..config import agent_name

# JSON-LD parsing excerpt from https://github.com/tophe112-source/mapsee-aggregator
# mapsee_ingest_jsonld.py, Git blob 836216a2a1131c3d030d91260a44d701c7aa6b61
# MIT License
# 
# Copyright (c) 2026 Conbinience LLC
# 
# Permission is hereby granted, free of charge, to any person obtaining a copy
# of this software and associated documentation files (the "Software"), to deal
# in the Software without restriction, including without limitation the rights
# to use, copy, modify, merge, publish, distribute, sublicense, and/or sell
# copies of the Software, and to permit persons to whom the Software is
# furnished to do so, subject to the following conditions:
# 
# The above copyright notice and this permission notice shall be included in all
# copies or substantial portions of the Software.
# 
# THE SOFTWARE IS PROVIDED "AS IS", WITHOUT WARRANTY OF ANY KIND, EXPRESS OR
# IMPLIED, INCLUDING BUT NOT LIMITED TO THE WARRANTIES OF MERCHANTABILITY,
# FITNESS FOR A PARTICULAR PURPOSE AND NONINFRINGEMENT. IN NO EVENT SHALL THE
# AUTHORS OR COPYRIGHT HOLDERS BE LIABLE FOR ANY CLAIM, DAMAGES OR OTHER
# LIABILITY, WHETHER IN AN ACTION OF CONTRACT, TORT OR OTHERWISE, ARISING FROM,
# OUT OF OR IN CONNECTION WITH THE SOFTWARE OR THE USE OR OTHER DEALINGS IN THE
# SOFTWARE.

_LD_RX = re.compile(r"<script[^>]*application/ld\+json[^>]*>(.*?)</script>", re.S | re.I)

def _parse_ld(block: str) -> Optional[Any]:
    """Parse one JSON-LD block, repairing the two ways real CMSes break it.

    A RAW CONTROL CHARACTER inside a string is the common one and it is
    expensive: a CMS drops the description straight into the block with its
    literal newlines, and strict JSON refuses the whole document. The Royal
    Lyceum's programme is 40 well-formed Event blocks behind exactly that, and
    every one was being discarded — while a REGEX looking for the same blocks
    saw them fine, which is how discovery came to propose pages the ingester
    could not read. `strict=False` accepts them; nothing else about the parse
    changes.
    """
    s = block.strip()
    for attempt in (s, re.sub(r"\\'", "'", s)):          # repair the invalid \' escape
        for strict in (True, False):                      # ...and raw control chars
            try:
                return json.loads(attempt, strict=strict)
            except Exception:
                continue
    return None


def _iter_items(doc: Any):
    if isinstance(doc, list):
        for d in doc:
            yield from _iter_items(d)
    elif isinstance(doc, dict):
        if "@graph" in doc and isinstance(doc["@graph"], list):
            yield from _iter_items(doc["@graph"])
        else:
            yield doc


# Most schema.org Event subtypes are spelled "...Event" (MusicEvent, TheaterEvent,
# SportsEvent), so a suffix test caught them — but not all of them are, and the
# exceptions are exactly the listings worth having. A destination site marks its
# summer blowout up as `Festival`, and this dropped every one of them on the
# floor without a word. Same for the others below.
_EVENT_TYPES = {"festival", "hackathon", "courseinstance", "eventseries"}


def _is_event(item: Dict[str, Any]) -> bool:
    t = item.get("@type")
    types = t if isinstance(t, list) else [t]
    return any(isinstance(x, str)
               and (x.endswith("Event") or x.strip().lower() in _EVENT_TYPES)
               for x in types)

def _page_events(page: str) -> List[Dict[str, Any]]:
    """Every schema.org Event on one page, in document order."""
    out = []
    for block in _LD_RX.findall(page or ""):
        doc = _parse_ld(block)
        if doc is not None:
            out.extend(item for item in _iter_items(doc) if _is_event(item))
    return out

# Brabble pilot. Keep virtual events before Mapsee's map-specific filter.

FOLLOW = r"hack|makeathon|event|competition|ideathon|challenge|conference|festival|register|apply|workshop|meetup|next page"


def events(html, source, kind, upcoming=False):
    for item in _page_events(html):
        name, start = item.get("name"), item.get("startDate")
        if not isinstance(name, str) or not name.strip() or not isinstance(start, str):
            continue
        try:
            first_day = date.fromisoformat(start[:10])
        except ValueError:
            continue
        if upcoming and first_day < date.today():
            continue
        types = item["@type"]
        types = types if isinstance(types, list) else [types]
        hack = any(str(t).lower() == "hackathon" for t in types) or bool(
            re.search(r"\b(hackathon|hackfest|codeathon|buildathon)\b", name, re.I))
        if kind == "hackathon" and not hack:
            continue
        if kind not in {"event","hackathon"} and kind not in [str(t).lower() for t in types]:
            continue
        if "EventCancelled" in str(item.get("eventStatus", "")):
            continue
        yield dict(record="event", source=source, title=name.strip(),
                   kind="hackathon" if hack else "event", start=start,
                   end=item.get("endDate"), attendance=item.get("eventAttendanceMode"),
                   location=item.get("location"), url=item.get("url"), types=types,
                   registration_deadline=None)


def public_format(url):
    try:
        p = urlsplit(url)
        return (p.scheme == "https" and p.hostname and not p.username
                and not p.password and p.port in {None, 443})
    except ValueError:
        return False


class Pilot(scrapy.Spider):
    name = "brabble_pilot"

    def __init__(self, options, **kwargs):
        super().__init__(**kwargs)
        self.opt = options
        self.hosts = {urlsplit(u).hostname for u in options.seeds}
        self.hosts.update(h.lower() for h in options.host)
        self.follow = re.compile(options.follow, re.I)
        self.queued, self.suggested, self.rows = set(), set(), set()

    async def start(self):
        for seed in self.opt.seeds:
            if seed not in self.queued and len(self.queued) < self.opt.pages:
                self.queued.add(seed)
                yield scrapy.Request(seed, callback=self.parse, meta={"level": 0})

    def emit(self, row):
        key = json.dumps(row, ensure_ascii=False, sort_keys=True)
        if key not in self.rows:
            self.rows.add(key)
            print(key, flush=True)

    def parse(self, response):
        if not isinstance(response, HtmlResponse):
            return
        for row in events(response.text, response.url, self.opt.kind, self.opt.upcoming):
            self.emit(row)
        level = response.meta["level"]
        if level >= self.opt.depth:
            return
        for a in response.css("a[href]"):
            if "nofollow" in a.attrib.get("rel", "").lower().split():
                continue
            label = " ".join(a.xpath("string(.)").get("").split())[:200]
            href = a.attrib["href"].strip()
            if not href or href.startswith("#") or not self.follow.search(href + " " + label):
                continue
            try:
                url = urldefrag(urljoin(response.url, href))[0]
            except ValueError:
                continue
            if not public_format(url):
                continue
            if urlsplit(url).hostname not in self.hosts:
                if url not in self.suggested and len(self.suggested) < 500:
                    self.suggested.add(url)
                    self.emit(dict(record="source_candidate", url=url,
                                   source=response.url, label=label))
            elif url not in self.queued and len(self.queued) < self.opt.pages:
                self.queued.add(url)
                yield scrapy.Request(url, callback=self.parse, meta={"level": level+1})


def demo():
    # Local fixtures exercise Scrapy's parser and the same link and event rules.
    from argparse import Namespace
    from contextlib import redirect_stdout
    from io import StringIO
    seed = "https://campus.example/events"
    spider = Pilot(Namespace(seeds=[seed], host=[], follow=FOLLOW,
                             pages=10, depth=2, upcoming=False, kind="hackathon"))
    doc = {"@type":"Hackathon", "name":"Campus Build", "startDate":"2030-05-20"}
    online = dict(doc, name="Remote Build", eventAttendanceMode="https://schema.org/OnlineEventAttendanceMode")
    items = [doc, online, dict(doc, name="Robotics Hackathon", **{"@type":"Event"}),
             dict(doc, name="Concert", **{"@type":"MusicEvent"}),
             dict(doc, eventStatus="https://schema.org/EventCancelled"),
             dict(doc, startDate="invalid"), {"@type":"Article","name":"Hackathon"}]
    markup = '<script type="application/ld+json">' + json.dumps({"@graph":items}) + '</script>'
    page = markup + ('<a href="/events/next">Events</a>' * 2 +
                     '<a href="https://club.example/hackathon">Apply</a>'
                     '<a href="/privacy">Privacy</a>')
    response = HtmlResponse(seed, body=page.encode(), encoding="utf8",
                            request=scrapy.Request(seed, meta={"level":0}))
    output = StringIO()
    with redirect_stdout(output):
        requests = list(spider.parse(response))
    rows = [json.loads(x) for x in output.getvalue().splitlines()]
    assert [r.url for r in requests] == [seed + "/next"]
    assert [r.get("title") for r in rows] == ["Campus Build","Remote Build","Robotics Hackathon",None]
    assert rows[-1]["record"] == "source_candidate"
    assert len(list(events(page, seed, "event"))) == 4
    assert len(list(events(page, seed, "musicevent"))) == 1
    assert not list(events(page.replace("2030-", "2001-"), seed, "event", True))
    assert all(r.get("registration_deadline") is None for r in rows)
    print(output.getvalue(), end="")
    print("Offline checks passed. All demo entries are fictional.", file=sys.stderr)


def main(argv=None):
    parser = argparse.ArgumentParser(prog="brabble listing", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("seeds", nargs="*")
    parser.add_argument("--host", action="append", default=[])
    parser.add_argument("--pages", type=int, default=30)
    parser.add_argument("--depth", type=int, default=2)
    parser.add_argument("--follow", default=FOLLOW)
    parser.add_argument("--kind", type=str.lower, default="hackathon")
    parser.add_argument("--upcoming", action="store_true")
    parser.add_argument("--demo", action="store_true")
    opt = parser.parse_args(argv)
    if opt.demo:
        return demo()
    if not opt.seeds or not all(public_format(u) for u in opt.seeds):
        parser.error("Provide trusted HTTPS seed URLs or run --demo.")
    if not 0 < len(opt.seeds) <= opt.pages <= 1000 or not 0 <= opt.depth <= 5:
        parser.error("Allow one page per seed, up to 1000 pages and depth 0–5.")
    re.compile(opt.follow)
    process = CrawlerProcess(settings={
        "ROBOTSTXT_OBEY":True, "USER_AGENT":agent_name()+"/1.0",
        "CONCURRENT_REQUESTS":4, "CONCURRENT_REQUESTS_PER_DOMAIN":1,
        "DOWNLOAD_DELAY":2, "DOWNLOAD_DELAY_JITTER":0,
        "DOWNLOAD_TIMEOUT":15, "DOWNLOAD_MAXSIZE":5_000_000,
        "REDIRECT_ENABLED":False, "METAREFRESH_ENABLED":False,
        "COOKIES_ENABLED":False, "RETRY_TIMES":1,
        "TELNETCONSOLE_ENABLED":False, "LOG_LEVEL":"INFO",
    })
    process.crawl(Pilot, options=opt)
    process.start()


if __name__ == "__main__":
    main()

