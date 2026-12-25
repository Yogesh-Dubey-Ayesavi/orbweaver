"""Canonical records as JSON, CSV or iCalendar (RFC 5545)."""
import csv
import io
import json
from datetime import datetime, timedelta, timezone

from . import normalize as N


def load_entities(conn, profile, include_leads=False, include_expired=False, history=False):
    statuses = ("active", "expired") if include_expired else ("active",)
    rows = conn.execute("SELECT * FROM entities WHERE profile=%s AND status = ANY(%s) AND (published OR %s) ORDER BY id",
                        (profile.name, list(statuses), include_leads)).fetchall()
    out = []
    for e in rows:
        srcs = conn.execute("SELECT url, source_id, priority, last_seen, closed FROM observations WHERE entity_id=%s ORDER BY priority, id",
                            (e["id"],)).fetchall()
        rec = {"id": e["id"], "profile": profile.name, "status": e["status"], "published": e["published"],
               "fields": e["canonical"], "provenance": e["provenance"], "updated_at": e["updated_at"],
               "sources": [{**s, "last_seen": s["last_seen"].isoformat()} for s in srcs]}
        if history:
            rec["history"] = [{**h, "at": h["at"].isoformat()} for h in conn.execute(
                "SELECT kind, field, old, new, at FROM changes WHERE entity_id=%s ORDER BY id", (e["id"],))]
        out.append(rec)
    return out


def to_json(records) -> str:
    return json.dumps(records, indent=2, ensure_ascii=False, default=lambda o: o.isoformat())


def to_csv(profile, records) -> str:
    props = list(profile.schema.props)
    buf = io.StringIO()
    w = csv.writer(buf, lineterminator="\n")
    w.writerow(["id", "status", "published", *props, "source_urls"])
    for r in records:
        w.writerow([r["id"], r["status"], r["published"],
                    *[N.label(r["fields"].get(p)) if not isinstance(r["fields"].get(p), (int, float, bool, list))
                      else json.dumps(r["fields"].get(p)) if r["fields"].get(p) is not None else "" for p in props],
                    " ".join(s["url"] for s in r["sources"] if s["url"])])
    return buf.getvalue()


# ---- iCalendar ------------------------------------------------------------------------------
def _esc(s):
    return str(s).replace("\\", "\\\\").replace(";", "\\;").replace(",", "\\,").replace("\r", "").replace("\n", "\\n")


def _fold(line):
    out, b = [], line.encode("utf-8")
    while len(b) > 75:
        cut = 75
        while (b[cut] & 0xC0) == 0x80:     # never split a UTF-8 character
            cut -= 1
        out.append(b[:cut].decode("utf-8"))
        b = b[cut:]
        b = b" " + b
    out.append(b.decode("utf-8"))
    return "\r\n".join(out)


def _when(value, label):
    """-> (property line, kind, python value) or None. Date-only is VALUE=DATE; UTC gets a Z; naive floats."""
    v = str(value)
    if len(v) == 10:
        d = datetime.fromisoformat(v).date()
        return f"{label};VALUE=DATE:{d:%Y%m%d}", "date", d
    d = datetime.fromisoformat(v)
    if d.tzinfo is not None:
        d = d.astimezone(timezone.utc)
        return f"{label}:{d:%Y%m%dT%H%M%S}Z", "utc", d
    return f"{label}:{d:%Y%m%dT%H%M%S}", "float", d


def to_ics(records, now=None) -> str:
    now = now or datetime.now(timezone.utc)
    lines = ["BEGIN:VCALENDAR", "VERSION:2.0", "PRODID:-//brabble//opportunity discovery//EN", "CALSCALE:GREGORIAN"]
    for r in records:
        f = r["fields"]
        if not f.get("startDate"):
            continue      # no date, no calendar entry
        start = _when(f["startDate"], "DTSTART")
        stamp = r.get("updated_at") or now
        lines += ["BEGIN:VEVENT", f"UID:{r['profile']}-{r['id']}@brabble.local",
                  f"DTSTAMP:{stamp.astimezone(timezone.utc):%Y%m%dT%H%M%SZ}", start[0],
                  f"SUMMARY:{_esc(N.label(f.get('name')))}"]
        if f.get("endDate"):
            end = _when(f["endDate"], "DTEND")
            if end[1] == start[1] and end[2] >= start[2]:
                if end[1] == "date":   # DTEND is exclusive for whole days
                    end = _when((end[2] + timedelta(days=1)).isoformat(), "DTEND")
                lines.append(end[0])
        if f.get("location"):
            lines.append(f"LOCATION:{_esc(N.label(f['location']))}")
        if f.get("description"):
            lines.append(f"DESCRIPTION:{_esc(f['description'])}")
        url = f.get("url") or next((s["url"] for s in r["sources"] if s["url"]), None)
        if url:
            lines.append(f"URL:{url}")
        lines.append("END:VEVENT")
    lines.append("END:VCALENDAR")
    return "\r\n".join(_fold(ln) for ln in lines) + "\r\n"
