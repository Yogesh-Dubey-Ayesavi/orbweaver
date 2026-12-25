#!/usr/bin/env python3
"""Fetch event pages with curl_cffi, summarize them.

    brabble crawl                      # every source in data/sources.json
    brabble crawl --group social       # only X and LinkedIn
    brabble crawl --url https://example.org/hackathon
    brabble crawl --save-pages         # keep fetched HTML in output/pages/

The crawler name comes from AGENT_NAME in .env. Results go to output/crawl.json.
"""
import argparse
import json
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from .. import ROOT
from .fetcher import PoliteFetcher
from .page import summarize

OUT = ROOT / "output"


def main(argv=None):
    ap = argparse.ArgumentParser(prog="brabble crawl", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--sources", default=str(ROOT / "data" / "sources.json"))
    ap.add_argument("--group", help="only sources in this group (organizer, social)")
    ap.add_argument("--url", action="append", default=[], help="crawl this URL instead of the sources file")
    ap.add_argument("--workers", type=int, default=6)
    ap.add_argument("--save-pages", action="store_true", help="keep fetched HTML in output/pages/")
    ap.add_argument("--out", default=str(OUT / "crawl.json"))
    args = ap.parse_args(argv)

    if args.url:
        sources = [{"name": u, "url": u, "group": "adhoc"} for u in args.url]
    else:
        sources = json.loads(Path(args.sources).read_text(encoding="utf-8"))
        if args.group:
            sources = [s for s in sources if s["group"] == args.group]
    if not sources:
        sys.exit("No sources selected.")

    fetcher = PoliteFetcher()
    pages = OUT / "pages"

    def run(src):
        row = fetcher.fetch(src["url"])
        row.update(site=src["name"], source_group=src["group"])
        body = row.pop("_body", None)
        if body is not None:
            row.update(summarize(body))
            if args.save_pages:
                pages.mkdir(parents=True, exist_ok=True)
                (pages / f"{src['name'].replace('/', '_')}.html").write_bytes(body)
        verdict = row.get("error") or f"HTTP {row.get('status')}"
        print(f"{src['name']:<20} {verdict}", flush=True)
        return row

    with ThreadPoolExecutor(args.workers) as pool:
        rows = list(pool.map(run, sources))

    out = Path(args.out)
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, indent=2, ensure_ascii=False), encoding="utf-8")
    fetched = sum(1 for r in rows if r.get("status") == 200)
    print(f"\n{len(rows)} sources: {fetched} fetched -> {out}")


if __name__ == "__main__":
    main()
