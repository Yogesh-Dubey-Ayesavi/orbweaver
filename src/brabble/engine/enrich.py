"""Read each listed record's own page again and keep what it states that the list did not: its picture, tickets and
prices, speakers, language, status, the host's link, and where on the map it is.

A harvest reads a record's own page only when the list leaves out an everyday fact (a place, a host). What only a
page's schema.org markup carries (`stated` fields: image, offers, performer, ...) is then never asked for, so it
stays empty although most event sites publish it. This pass asks for it.

    discover enrich --profile NAME [--missing image,offers] [--workers 16] [--minutes 60] [--limit N]

Each page read is kept as one more observation of the record it belongs to (`page:<address>`), so the record is
rebuilt from all it was told, by the usual priorities, and a later run reads it again only when the page changed.
Where it is on the map is read, in this order, from the markup's own place (`location.geo`), the page's map meta
tags, a map link on the page, and coordinates in the page's app data when the page holds exactly one pair.
"""
import hashlib
import json
import re
import threading
import time
from collections import Counter, defaultdict
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import zip_longest

from lxml import etree, html as lhtml

from . import normalize as N
from . import urls
from .extract import Candidate
from .ingest import ingest
from .learn import Site, marked_up

GEO = ("latitude", "longitude")
_PAIR = re.compile(r'"lat(?:itude)?"\s*:\s*"?(-?\d{1,2}\.\d{3,})"?\s*,\s*"(?:lng|lon|long|longitude)"\s*:\s*"?(-?\d{1,3}\.\d{3,})')
_MAP_LINK = re.compile(r"(?:google\.[a-z.]+/maps|maps\.google\.[a-z.]+|maps\.apple\.com|openstreetmap\.org)[^\"'<> ]*?"
                       r"(?:[?&](?:q|query|ll|daddr|destination|mlat)=|/@|/place/[^/]*/@)(-?\d{1,2}\.\d{3,})(?:%2C|,|&mlon=)\s*(-?\d{1,3}\.\d{3,})")


def _real(lat, lng):
    try:
        lat, lng = float(lat), float(lng)
    except (TypeError, ValueError):
        return None
    if not (-90 <= lat <= 90 and -180 <= lng <= 180) or (abs(lat) < 0.01 and abs(lng) < 0.01):
        return None
    return round(lat, 6), round(lng, 6)


def _in_markup(v):
    """A point the markup's place states: {geo: {latitude, longitude}} or latitude/longitude on the place itself."""
    if isinstance(v, list):
        return next(filter(None, map(_in_markup, v)), None)
    if not isinstance(v, dict):
        return None
    got = _real(v.get("latitude"), v.get("longitude"))
    return got or next(filter(None, (_in_markup(v.get(k)) for k in ("geo", "address", "location") if v.get(k))), None)


def _of_a_place(text, m):
    """Is this pair in an object of its own, or in one that describes a place? The top of a page's data often holds the
    visitor's: {"countryCode": "IN", "latitude": ..., "initialLocale": "en"}."""
    start, end = text.rfind("{", max(0, m.start() - 600), m.start()), text.find("}", m.end(), m.end() + 600)
    keys = {k.lower() for k in re.findall(r'"(\w+)"\s*:', text[start + 1 if start >= 0 else max(0, m.start() - 600):m.start()] + text[m.end():end if end >= 0 else m.end() + 600])} - {"@type", "type"}
    return not keys or any(w in k for k in keys for w in ("address", "city", "venue", "place", "street", "location", "name"))


def point(text, root, location):
    """(latitude, longitude, how) of the event's place, or None. Never a guess between two places."""
    got = _in_markup(location)
    if got:
        return (*got, "markup")
    if root is not None:
        meta = {(m.get("property") or m.get("name") or "").lower(): m.get("content") for m in root.xpath("//meta[@content]")}
        for la, lo in (("place:location:latitude", "place:location:longitude"), ("og:latitude", "og:longitude"),
                       ("event:location:latitude", "event:location:longitude")):
            got = _real(meta.get(la), meta.get(lo))
            if got:
                return (*got, "meta")
        for k in ("geo.position", "icbm"):
            parts = re.split(r"[;,]\s*", meta.get(k) or "")
            if len(parts) == 2 and (got := _real(*parts)):
                return (*got, "meta")
    links = {_real(a, b) for a, b in _MAP_LINK.findall(text)} - {None}
    if len(links) == 1:
        return (*links.pop(), "map link")
    pairs = {(round(a, 3), round(b, 3)): (a, b) for a, b in filter(None, (_real(m[1], m[2]) for m in _PAIR.finditer(text) if _of_a_place(text, m)))}
    if len(pairs) == 1:
        return (*next(iter(pairs.values())), "app data")
    return None


def _wanted(profile):
    """The fields a page can add: every stated one, the map point, and the everyday facts the profile keeps."""
    return [k for k in profile.schema.props if k not in (profile.name_field, "url")]


def _order(rows):
    """One record of each website in turn, so no site is asked twice in a row while others wait."""
    by = defaultdict(list)
    for r in rows:
        by[urls.host(r["url"])].append(r)
    return [r for batch in zip_longest(*by.values()) for r in batch if r]


def enrich(store, profile, fetcher, *, missing=None, workers=16, minutes=None, limit=None, out=print, now=None):
    """Read the own page of every listed record that lacks one of `missing` (default: any stated field or the map
    point); keep what it states. -> Counter of what happened."""
    now = now or datetime.now(timezone.utc)
    props = profile.schema.props
    missing = [m for m in (missing or [k for k, p in props.items() if p.stated] + [g for g in GEO if g in props]) if m in props]
    site, stats, lock = Site(profile, fetcher, now), Counter(), threading.Lock()
    with store.connect() as conn:
        run_id = conn.execute("INSERT INTO runs(profile, kind, started_at, status) VALUES (%s,'enrich',%s,'running') RETURNING id",
                              (profile.name, now)).fetchone()["id"]
        done = {r["url"] for r in conn.execute(
            "SELECT url FROM observations WHERE profile=%s AND source_id LIKE 'enrich:%%' AND last_fetched > %s - interval '7 days'",
            (profile.name, now))}
        rows = []
        for e in conn.execute("SELECT id, canonical FROM entities WHERE profile=%s AND status='active' AND published ORDER BY id",
                              (profile.name,)):
            c, url = e["canonical"], str(e["canonical"].get("url") or "")
            if url.startswith("http") and url not in done and any(c.get(m) in (None, "", [], {}) for m in missing):
                rows.append({"id": e["id"], "url": url, "name": N.label(c.get(profile.name_field))})
    rows = _order(rows)[: limit or None]
    stop = time.monotonic() + 60 * minutes if minutes else None
    out(f"[{profile.name}:enrich] {len(rows)} records lack one of: {', '.join(missing)}")

    def one(r):
        if stop and time.monotonic() > stop:
            with lock:
                stats["left_for_next_run"] += 1
            return
        try:
            res = fetcher.fetch(r["url"])
            if not res.ok or not res.body:
                with lock:
                    stats["unread"] += 1
                return
            at = res.final_url or r["url"]
            got, raws = marked_up(site, res.body, at, r["name"])
            text = res.body.decode("utf-8", "replace")
            try:
                root = lhtml.fromstring(text)
            except (etree.ParserError, ValueError):
                root = None
            where = point(text, root, got.get("location")) if "latitude" in props else None
            if where:
                got["latitude"], got["longitude"] = where[0], where[1]
                raws["latitude"] = raws["longitude"] = f"{where[2]}: {where[0]},{where[1]}"
            got = {k: v for k, v in got.items() if k in props and v not in (None, "", [], {})}
            got.pop(profile.name_field, None)
            if not got:
                with lock:
                    stats["nothing_stated"] += 1
                return
            got["url"] = r["url"]
            cand = Candidate(got, {k: {"raw": str(raws.get(k))[:300], "method": "jsonld" if k not in GEO else "map"} for k in got},
                             source_id=f"enrich:{urls.url_key(r['url'])}", url=r["url"])
            for err in profile.schema.validate(cand.fields):          # a value of the wrong shape is dropped, not the page
                k = re.split(r"[:.]", err)[0]
                if k != "url":
                    cand.fields.pop(k, None), cand.evidence.pop(k, None)
            local = Counter()
            with store.tx() as tx:
                ingest(tx, profile, cand, url=r["url"], doc_key=None, priority=2, lead_url=r["url"], origin=at,
                       content_hash=hashlib.sha256(N.jdump(cand.fields).encode()).hexdigest(), run_id=run_id, now=now,
                       stats=local, force_entity=r["id"])
            with lock:
                stats["read"] += 1
                stats["map_point"] += bool(where)
                for k in cand.fields:
                    stats[f"gave:{k}"] += 1
        except Exception as exc:  # noqa: BLE001 - one odd page must not stop the pass
            with lock:
                stats["errors"] += 1
            out(f"  ! {r['url'][:80]}: {type(exc).__name__}: {str(exc)[:100]}")

    started = time.monotonic()
    with ThreadPoolExecutor(workers) as pool:
        for i, _ in enumerate(pool.map(one, rows), 1):
            if i % 250 == 0:
                out(f"  {i}/{len(rows)} pages, {stats['read']} gave facts, {stats['map_point']} map points, "
                    f"{(time.monotonic() - started) / 60:.0f} min")
    with store.connect() as conn:
        conn.execute("UPDATE runs SET status='done', finished_at=%s, stats=%s WHERE id=%s",
                     (datetime.now(timezone.utc), json.dumps(dict(stats)), run_id))
    out(f"[{profile.name}:enrich] " + ", ".join(f"{k}={v}" for k, v in sorted(stats.items())))
    return stats
