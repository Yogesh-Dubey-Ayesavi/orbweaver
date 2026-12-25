"""Score every learned site on what it has given us over time, and stop visiting the ones that give little.

Each harvest leaves one line per address in `site_history`. The score (0-100) weighs four things, each 0 to 1:
  yield     upcoming records that no other site gave us (shared ones count a quarter), against `good_yield`
  fresh     records first seen after the first harvest, per 30 days, against `good_fresh`
  complete  how many of the profile's fields its records fill
  reliable  how often its list could be read

Something not known yet (freshness, in the first week) is left out of the average, not counted as zero.
A site is retired when it scores under `retire_below` or has added nothing for `stale_after`, but never before
`min_harvests` harvests over `min_age`, and never if `keep` names it. Retired is not deleted: its records stay,
and after `recheck_after` it is read once more and returns if it has something new that nobody else had.
Every number is set in the profile under `site_scoring`.
"""
import math
from collections import defaultdict
from datetime import timedelta

from .profile import parse_duration

PARTS = ("yield", "fresh", "complete", "reliable")


def age(text):
    return timedelta(seconds=parse_duration(text))


def assess(rows, rules, now):
    """rows: one address's harvests, oldest first. {"score", "parts", "harvests", "days", "only_here", "new_30d", "last_new"}"""
    rows = [r for r in rows if r["at"] >= now - age(rules["window"])]
    if not rows:
        return None
    read = [r for r in rows if r["ok"]]
    days = (now - rows[0]["at"]).total_seconds() / 86400
    recent = read[-5:]
    mean = lambda k: sum(r[k] for r in recent) / len(recent) if recent else 0.0      # noqa: E731
    only, live = mean("only_here"), mean("live")
    worth = only + 0.25 * max(0.0, live - only)
    later = [r for r in read if r is not read[0]]          # everything is new the first time; that says nothing about pace
    new30 = sum(r["new"] for r in later) / days * 30 if later and days >= 7 else None
    filled = [r["fill"] for r in recent if r["live"]]
    parts = {
        "yield": min(1.0, math.log1p(worth) / math.log1p(rules["good_yield"])),
        "fresh": None if new30 is None else min(1.0, new30 / rules["good_fresh"]),
        "complete": sum(filled) / len(filled) if filled else None,
        "reliable": len(read) / len(rows)}
    w = {k: rules["weights"].get(k, 0) for k in PARTS if parts[k] is not None}
    total = sum(w.values())
    last = next((r["at"] for r in reversed(later) if r["new"]), None) or rows[0]["at"]
    return {"score": round(100 * sum(parts[k] * w[k] for k in w) / total, 1) if total else 0.0,
            "parts": {k: None if v is None else round(v, 2) for k, v in parts.items()},
            "harvests": len(rows), "days": round(days, 1), "only_here": round(only, 1), "live": round(live, 1),
            "new_30d": None if new30 is None else round(new30, 1), "last_new": last}


def verdict(a, rules, url, now):
    """Why this site should be retired, or None."""
    if any(k in url for k in rules["keep"]) or a["harvests"] < rules["min_harvests"] or timedelta(days=a["days"]) < age(rules["min_age"]):
        return None
    if now - a["last_new"] >= age(rules["stale_after"]):
        return f"nothing new for {(now - a['last_new']).days} days"
    if a["score"] < rules["retire_below"]:
        return f"score {a['score']:g} is under {rules['retire_below']:g} ({a['only_here']:g} records of its own, {a['new_30d'] or 0:g} new a month)"
    return None


def history(conn, profile):
    """{url_key: harvests since the site was last (re)admitted, oldest first}"""
    out = defaultdict(list)
    for r in conn.execute("SELECT h.* FROM site_history h JOIN site_plans p USING (profile, url_key) WHERE h.profile=%s "
                          "AND (p.judged_from IS NULL OR h.at >= p.judged_from) ORDER BY h.at", (profile.name,)):
        out[r["url_key"]].append(r)
    return out


def review(conn, profile, now, only=None):
    """Score the sites (or just the addresses in `only`), then retire or readmit. [(url, what happened)]"""
    rules, said = profile.site_scoring, []
    hist = history(conn, profile)
    for p in conn.execute("SELECT url_key, url, status FROM site_plans WHERE profile=%s", (profile.name,)).fetchall():
        a = assess(hist.get(p["url_key"], []), rules, now)
        if a is None or (only is not None and p["url_key"] not in only):
            continue
        conn.execute("UPDATE site_plans SET score=%s WHERE profile=%s AND url_key=%s", (a["score"], profile.name, p["url_key"]))
        last = hist[p["url_key"]][-1]
        if p["status"] == "retired":
            if last["ok"] and last["new"] and last["only_here"]:
                restore(conn, profile, p["url_key"], now)
                said.append((p["url"], f"back: {last['new']} new records"))
            else:
                conn.execute("UPDATE site_plans SET retired_at=%s WHERE profile=%s AND url_key=%s", (now, profile.name, p["url_key"]))
        elif p["status"] in ("learned", "drifted") and rules["retire"]:
            why = verdict(a, rules, p["url"], now)
            if why:
                retire(conn, profile, p["url_key"], why, now)
                said.append((p["url"], f"retired: {why}"))
    return said


def retire(conn, profile, url_key, why, now):
    conn.execute("UPDATE site_plans SET status='retired', reason=%s, retired_at=%s WHERE profile=%s AND url_key=%s",
                 (why, now, profile.name, url_key))


def restore(conn, profile, url_key, now):
    """Admitted again with a clean slate: judged only on what it does from here on."""
    conn.execute("UPDATE site_plans SET status='learned', reason=NULL, retired_at=NULL, judged_from=%s WHERE profile=%s AND url_key=%s",
                 (now, profile.name, url_key))


def table(conn, profile, now):
    """Every site with a plan, best first: [{url, status, score, ...assess()}]"""
    hist = history(conn, profile)
    out = []
    for p in conn.execute("SELECT url_key, url, status, reason FROM site_plans WHERE profile=%s AND plan IS NOT NULL", (profile.name,)):
        out.append({**(assess(hist.get(p["url_key"], []), profile.site_scoring, now) or {"score": None}), **p})
    return sorted(out, key=lambda r: (r["status"] == "retired", -(r["score"] if r["score"] is not None else -1), r["url"]))
