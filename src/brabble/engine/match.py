"""Entity matching: strong keys, then configurable fuzzy comparison with vetoes and conflicts.

Everything here is a pure function of a profile and two field dicts, so thresholds can be
tuned against labeled pairs without a database (see `evaluate_pairs`).
"""
import re
import unicodedata
from datetime import date, datetime, timedelta

from rapidfuzz import fuzz

from . import normalize as N
from . import urls

LEGAL = {"inc", "llc", "ltd", "limited", "corp", "corporation", "co", "gmbh", "pvt", "private", "plc", "llp"}
STOP = LEGAL | {"the", "of", "and", "for", "in", "at", "a", "an"}
MIN_NAME_SCORE = 0.75
EDITION_DAYS = 120       # one name this far apart is another edition, even at the same address
CLOSES = "registration_deadline"
VAGUE = {"usa", "india", "online", "virtual", "remote", "type", "place", "name", "address", "postaladdress", "addresscountry",
         "addresslocality", "addressregion", "streetaddress", "postalcode", "country", "the", "and", "university", "college", "institute",
         "other", "tba", "tbd", "various", "multiple", "locations", "venue"}


def fold(s) -> str:
    s = unicodedata.normalize("NFKD", str(s)).encode("ascii", "ignore").decode().lower()
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9]+", " ", s)).strip()


def comparable(s) -> str:
    return " ".join(t for t in fold(s).split() if t not in LEGAL)


def tokens(s) -> list[str]:
    """Blocking tokens: significant words, so we only compare against plausible entities."""
    return sorted({t for t in fold(s).split() if len(t) >= 4 and t not in STOP})


def identity(v) -> str:
    """The identifying part of a value: a PropertyValue's id, an org's name, a URL's canonical form."""
    if isinstance(v, dict):
        val = v.get("value") if v.get("value") is not None else N.label(v)
        pid = v.get("propertyID")
        return fold(f"{pid} {val}" if pid else val)
    s = str(v)
    return fold(urls.url_key(s)) if re.match(r"https?://", s) else fold(s)


def _compare(profile) -> dict:
    """{field: (weight, min_similarity | None)} from `compare`: a list, {field: weight} or {field: {weight, min}}."""
    cmp_ = profile.dedup["compare"]
    if not isinstance(cmp_, dict):
        return {f: (3 if f == profile.name_field else 1, None) for f in cmp_}
    return {f: ((v.get("weight", 1), v.get("min")) if isinstance(v, dict) else (v, None)) for f, v in cmp_.items()}


def weights(profile) -> dict:
    return {f: w for f, (w, _) in _compare(profile).items()}


def _day(v):
    try:
        return date.fromisoformat(str(v)[:10])
    except ValueError:
        return None


def similarity(profile, prop, a, b) -> float | None:
    kind = profile.schema.props[prop].kind
    if kind in ("date", "datetime"):
        da, db = _day(a), _day(b)
        if not da or not db:
            return None
        delta, window = abs((da - db).days), profile.dedup["date_window_days"]
        return 1.0 if delta == 0 else max(0.0, 1 - delta / (window + 1)) if delta <= window else 0.0
    if kind == "url":
        return 1.0 if urls.url_key(a) == urls.url_key(b) else 0.0
    if kind in ("number", "integer", "boolean"):
        return 1.0 if a == b else 0.0
    sa, sb = comparable(N.label(a)), comparable(N.label(b))
    if not sa or not sb:
        return None
    ratio = fuzz.token_sort_ratio if prop == profile.name_field else fuzz.token_set_ratio
    return ratio(sa, sb) / 100


def veto(profile, a, b) -> str | None:
    """Dates this far apart are different editions, whatever the names say."""
    d = profile.dedup
    fields = d["veto_fields"] if d["veto_fields"] is not None else (["startDate"] if "startDate" in weights(profile) else [])
    for f in fields:
        da, db = _day(a.get(f)), _day(b.get(f))
        if da and db and abs((da - db).days) > d["date_veto_days"]:
            return f"{f} differs by {abs((da - db).days)} days"
    return None


def other_time(a, b) -> bool:
    """Two showings of one thing: the second night of a concert, next week's class. Not two showings: one address whose
    time moved, or two sites that differ by no more than a time zone."""
    sa, sb = str(a.get("startDate") or ""), str(b.get("startDate") or "")
    if not _day(sa) or not _day(sb) or sa == sb:
        return False
    ua, ub = str(a.get("url") or ""), str(b.get("url") or "")
    if ua and ub and urls.url_key(ua) == urls.url_key(ub):
        return False
    if len(sa) == 10 and len(sb) == 10:
        return True
    ta, tb = (datetime.fromisoformat(s) for s in (sa, sb))
    if len(sa) > 10 and len(sb) > 10:
        apart = abs(ta.replace(tzinfo=None) - tb.replace(tzinfo=None))
        return apart > (timedelta(minutes=30) if ua and ub and urls.host(ua) == urls.host(ub) else timedelta(hours=20))
    day, at = (_day(sa), tb) if len(sa) == 10 else (_day(sb), ta)
    if at.tzinfo is None:
        return at.date() != day
    since = at.replace(tzinfo=None) - datetime(day.year, day.month, day.day)      # that day, somewhere on earth
    return not timedelta(hours=-14) <= since < timedelta(hours=36)


def conflict(profile, a, b) -> str | None:
    """Both sides state a value for a conflict field and the values differ: keep them apart."""
    if profile.dedup["each_time"] and other_time(a, b):
        return f"startDate: {a['startDate']} vs {b['startDate']}"
    for f in profile.dedup["conflicts"]:
        va, vb = a.get(f), b.get(f)
        if va in (None, "") or vb in (None, ""):
            continue
        if identity(va) != identity(vb):
            return f"{f}: '{N.label(va)}' vs '{N.label(vb)}'"
    return None


def name_key(name):
    """A name without its year: 'Cosmo Fest 2027', 'Cosmo Fest’27' and 'Cosmo Fest' may be one, the dates decide."""
    return " ".join(re.sub(r"\b(20)?\d\d\b", " ", comparable(re.sub(r"[’'`´‘]", " ", str(name or "")))).split())


def says(v) -> str:
    """The words a value holds for a reader: no addresses, no type names, nothing of a record that only links."""
    if isinstance(v, dict):
        return " ".join(filter(None, (says(x) for k, x in v.items() if not k.startswith("@") and k not in ("url", "sameAs", "image"))))
    if isinstance(v, list):
        return " ".join(filter(None, map(says, v)))
    return "" if v is None or re.match(r"https?://", str(v)) else str(v)


def _same_occasion(profile, a, b, strict=False):
    """One name and the same time, with no contradiction about the place: one thing, told by two sites that word the
    rest differently (the host on one, the league it belongs to on the other). The same time is the same first day, or
    the same last day, or the same day entries close: some sites give the day entries open as the start. One name at one address is one thing even if
    its dates moved. `strict`: the place must agree, not just be unstated; asked of two records from one site, which
    usually lists two things because they are two."""
    if conflict(profile, a, b) or "startDate" not in weights(profile):
        return False
    na, nb = (name_key(N.label(x.get(profile.name_field))) for x in (a, b))
    da, db = _day(a.get("startDate")), _day(b.get("startDate"))
    if len(na) < 6 or na != nb or not da or not db:
        return False
    last = profile.expiration.get("field")
    ea, eb = (_day(x.get(last)) if last else None for x in (a, b))
    gap, ends = abs((da - db).days), bool(ea and eb and abs((ea - eb).days) <= 1)
    if gap > EDITION_DAYS and not ends:
        return False
    shut_a, shut_b = _day(a.get(CLOSES)), _day(b.get(CLOSES))
    ends = ends or bool(shut_a and shut_b and abs((shut_a - shut_b).days) <= 1 and gap <= EDITION_DAYS)
    own = lambda x: {urls.url_key(x[f]) for f, p in profile.schema.props.items()       # noqa: E731
                     if p.kind == "url" and isinstance(x.get(f), str)}
    if own(a) & own(b):
        return True
    if not (gap <= 1 or ends) or (gap > 1 and strict):
        return False
    pa, pb = (set(re.findall(r"[a-z]{3,}", fold(says(x.get("location"))))) - VAGUE for x in (a, b))
    if pa & pb or (not strict and (not pa or not pb)):
        return True
    # one names the town and the other the building: the host may settle it, if first and last day are both the same
    wa, wb = (p | (set(re.findall(r"[a-z]{3,}", fold(says(x.get("organizer"))))) - VAGUE) for p, x in ((pa, a), (pb, b)))
    return not strict and gap == 0 and ends and bool((wa & wb) - set(na.split()))


def decide(profile, a, b):
    """('merge' | 'review' | 'none', score, detail) for a new record `a` against an entity `b`."""
    same = _same_occasion(profile, a, b)
    why = not same and (veto(profile, a, b) or conflict(profile, a, b))
    if why:
        return "none", 0.0, {"blocked": why}
    num = den = n = 0
    detail, below = {}, []
    for f, (w, floor) in _compare(profile).items():
        if a.get(f) in (None, "") or b.get(f) in (None, ""):
            continue
        s = similarity(profile, f, a[f], b[f])
        if s is None:
            continue
        detail[f] = round(s, 3)
        num, den, n = num + w * s, den + w, n + 1
        if floor is not None and s < floor:
            below.append(f)
    score = num / den if den else 0.0
    t = profile.dedup["thresholds"]
    if detail.get(profile.name_field, 0) < MIN_NAME_SCORE:
        return "none", score, detail
    # Enough independent evidence: at least `min_fields` agreeing facts, and two facts only count
    # when one of them is a date (a name and an organizer alone do not pin down one occurrence).
    dated = any(profile.schema.props[f].kind in ("date", "datetime") for f in detail)
    if below:     # a field the profile says must agree does not: a person decides, never an automatic merge
        detail["below_minimum"] = below
        return ("review" if score >= t["review"] else "none"), score, detail
    if same:
        return "merge", max(score, t["merge"]), {**detail, "same": "name, day and place"}
    if score >= t["merge"] and n >= profile.dedup["min_fields"] and (n >= 3 or dated):
        return "merge", score, detail
    if score >= t["review"]:
        return "review", score, detail
    return "none", score, detail


def strong_key_value(profile, key_fields, fields) -> str | None:
    """A key counts only if every part is present and none is a shared homepage."""
    parts = []
    for f in key_fields:
        v = fields.get(f)
        if v in (None, ""):
            return None
        if profile.schema.props[f].kind == "url":
            if urls.is_generic(v):
                return None
            parts.append(urls.url_key(v))
        else:
            parts.append(identity(v))
    return "|".join(parts) if all(parts) else None


def evaluate_pairs(profile, pairs):
    """pairs: [{'a': fields, 'b': fields, 'same': bool}] -> confusion counts at the profile's thresholds."""
    out = {"true_merge": 0, "false_merge": 0, "missed": 0, "true_separate": 0, "review": 0, "errors": []}
    for i, p in enumerate(pairs):
        verdict, score, detail = decide(profile, p["a"], p["b"])
        if verdict == "review":
            out["review"] += 1
        elif verdict == "merge" and p["same"]:
            out["true_merge"] += 1
        elif verdict == "merge":
            out["false_merge"] += 1
            out["errors"].append({"pair": i, "kind": "false_merge", "score": round(score, 3), "detail": detail})
        elif p["same"]:
            out["missed"] += 1
        else:
            out["true_separate"] += 1
    return out
