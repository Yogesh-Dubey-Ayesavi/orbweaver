"""Named parsers and value normalization.

A profile can only pick a parser by name from PARSERS; nothing in a profile is executed.
Unknown or unsupported values come back as None and stay empty in the record.
"""
import html
import json
import re
import unicodedata
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from . import urls

MONTH = (r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|"
         r"Sep(?:t(?:ember)?)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)")
_D = r"\d{1,2}(?:st|nd|rd|th)?"
_TZ = r"(?:Z|UTC|GMT|IST|PST|PDT|EST|EDT|CST|CDT|MST|MDT|CET|CEST|BST|JST|AEST|[+-]\d{2}:?\d{2})"
_TIME = rf"(?:[T ,@]+(?:at\s+)?\d{{1,2}}:\d{{2}}(?::\d{{2}})?\s*(?:[AaPp]\.?[Mm]\.?)?(?:\s*{_TZ}\b)?)?"
_DATE = rf"(?:\d{{4}}-\d{{2}}-\d{{2}}|{MONTH}\.?\s+{_D},?\s+\d{{4}}|{_D}\s+{MONTH}\.?,?\s+\d{{4}})"
DATE_RX = re.compile(_DATE + _TIME, re.I)
_SEP = r"\s*(?:-|–|—|to|until|through)\s*"
RANGES = [  # (regex, how to read it); the last digits of a year are not a day: '15 Nov 2026 - 17 Jan 2027'
    (re.compile(rf"({MONTH})\.?\s+({_D}){_SEP}({MONTH})\.?\s+({_D}),?\s+(\d{{4}})", re.I), "m d m d y"),
    (re.compile(rf"({MONTH})\.?\s+({_D}){_SEP}({_D}),?\s+(\d{{4}})", re.I), "m d d y"),
    (re.compile(rf"(?<!\d)({_D}){_SEP}({_D})\s+({MONTH})\.?,?\s+(\d{{4}})", re.I), "d d m y"),
    (re.compile(rf"(?<!\d)({_D})\s+({MONTH}){_SEP}({_D})\s+({MONTH})\.?,?\s+(\d{{4}})", re.I), "d m d m y"),
]
_DP = {"RETURN_AS_TIMEZONE_AWARE": False, "PREFER_DAY_OF_MONTH": "first", "STRICT_PARSING": False}
_CUR = {"$": "USD", "US$": "USD", "₹": "INR", "RS": "INR", "RS.": "INR", "€": "EUR", "£": "GBP"}
_CODES = {"USD", "INR", "EUR", "GBP", "CAD", "AUD", "SGD", "JPY", "CHF", "NZD", "AED", "SEK", "NOK", "DKK", "PLN", "CZK", "ZAR", "BRL",
          "MXN", "THB", "MYR", "IDR", "KRW", "TWD", "HKD", "CNY", "ILS", "SAR", "QAR", "KES", "NGN", "LKR", "BDT", "NPR", "PKR", "EGP"}
_MULT = {"k": 1e3, "thousand": 1e3, "m": 1e6, "million": 1e6, "lakh": 1e5, "lakhs": 1e5, "lac": 1e5,
         "lacs": 1e5, "crore": 1e7, "crores": 1e7, "cr": 1e7}
_NUM = r"\d[\d,]*(?:\.\d+)?"
_MULT_RX = r"(?P<mult>(?i:thousand|million|lakhs?|lacs?|crores?|cr\b|[kml]\b))?"


class Ctx:
    """What a parser may know: the page address (for relative links) and the default time zone."""
    def __init__(self, base_url=None, tz=None, abbreviations=None):
        self.base_url, self.tz, self.abbreviations = base_url, tz, abbreviations


# --- text ------------------------------------------------------------------
def clean(s) -> str:
    s = unicodedata.normalize("NFKC", html.unescape(str(s)))
    return re.sub(r"\s+", " ", s).strip()


def p_text(s, ctx=None):
    s = clean(str(s).split("\n", 1)[0])
    s = re.sub(r"[\s.,;:|-]+$", "", s[:200]).strip()
    return s if re.search(r"\w", s) else None


def p_list(s, ctx=None):
    items = [clean(x) for x in re.split(r"[,;|\n]", str(s))]
    return [x for x in items if x] or None


# --- dates -----------------------------------------------------------------
def _month_num(name: str) -> int:
    return datetime.strptime(name[:3].title(), "%b").month


def _iso_utc(dt: datetime, tz: str | None) -> str:
    if dt.tzinfo is None and tz:
        dt = dt.replace(tzinfo=ZoneInfo(tz))
    if dt.tzinfo is not None:
        dt = dt.astimezone(timezone.utc)
    return dt.replace(microsecond=0).isoformat()


# dateparser reads "IST" as Israel time. These are the only abbreviations accepted, with fixed
# offsets in minutes; a profile may extend or override them in crawl.timezone_abbreviations.
TZ_ABBR = {"Z": 0, "UTC": 0, "GMT": 0, "EST": -300, "EDT": -240, "CST": -360, "CDT": -300, "MST": -420,
           "MDT": -360, "PST": -480, "PDT": -420, "CET": 60, "CEST": 120, "JST": 540, "AEST": 600, "IST": 330}
_TZ_TAIL = re.compile(rf"\s*({_TZ})$", re.I)


def p_datetime(s, ctx=None, date_only=False):
    """First dated token in `s` (a year is required). A date without a time stays a date.
    A time with an unrecognized zone abbreviation is unknown rather than guessed."""
    m = DATE_RX.search(str(s))
    if not m:
        return None
    tok = m.group(0).strip()
    if re.fullmatch(r"\d{4}-\d{2}-\d{2}", tok):
        try:
            return date.fromisoformat(tok).isoformat()
        except ValueError:
            return None
    has_time = bool(re.search(r"\d{1,2}:\d{2}", tok))
    try:
        dt = datetime.fromisoformat(tok)
    except ValueError:
        dt = None
        offset = None
        tz_m = _TZ_TAIL.search(tok) if has_time else None
        if tz_m:
            abbr = tz_m.group(1).upper()
            table = {**TZ_ABBR, **{k.upper(): v for k, v in ((ctx.abbreviations if ctx else None) or {}).items()}}
            if re.fullmatch(r"[+-]\d{2}:?\d{2}", abbr):
                sign = -1 if abbr[0] == "-" else 1
                digits = abbr[1:].replace(":", "")
                offset = sign * (int(digits[:2]) * 60 + int(digits[2:]))
            elif abbr in table:
                offset = table[abbr]
            else:
                return None
            tok = tok[:tz_m.start()]
        import dateparser  # slow to import; only needed for free-text dates
        dt = dateparser.parse(tok, languages=["en"], settings=_DP)
        if dt is not None and offset is not None:
            dt = dt.replace(tzinfo=timezone(timedelta(minutes=offset)))
    if dt is None:
        return None
    if date_only or not has_time:
        return dt.date().isoformat()
    return _iso_utc(dt, ctx.tz if ctx else None)


def p_date(s, ctx=None):
    return p_datetime(s, ctx, date_only=True)


def date_range(s):
    """(start, end) as YYYY-MM-DD from '10-12 April 2026', 'Mar 30 - Apr 2, 2026' or two full dates."""
    s = str(s)
    for rx, shape in RANGES:
        m = rx.search(s)
        if not m:
            continue
        g = [re.sub(r"\D*$", "", x) if x[0].isdigit() else x for x in m.groups()]
        try:
            if shape == "m d m d y":
                m1, d1, m2, d2, y = g
            elif shape == "m d d y":
                m1, d1, d2, y = g; m2 = m1
            elif shape == "d d m y":
                d1, d2, m1, y = g; m2 = m1
            else:
                d1, m1, d2, m2, y = g
            return (date(int(y), _month_num(m1), int(d1)).isoformat(),
                    date(int(y), _month_num(m2), int(d2)).isoformat())
        except ValueError:
            return None, None
    found = [p_date(m.group(0)) for m in DATE_RX.finditer(s)]
    found = [f for f in found if f]
    return (found[0], found[1] if len(found) > 1 else None) if found else (None, None)


def p_date_start(s, ctx=None):
    return date_range(s)[0]


def p_date_end(s, ctx=None):
    return date_range(s)[1]


# --- numbers ---------------------------------------------------------------
def _amount(num: str, mult: str | None) -> float:
    return float(num.replace(",", "")) * _MULT.get((mult or "").lower(), 1)


def p_number(s, ctx=None):
    m = re.search(rf"({_NUM})\s*{_MULT_RX}", str(s), re.I)
    if not m:
        return None
    v = _amount(m.group(1), m.group("mult"))
    return int(v) if v == int(v) else v


def p_integer(s, ctx=None):
    v = p_number(s)
    return int(v) if v is not None else None


def p_money(s, ctx=None):
    """'$25,000' -> 'USD 25000'. A figure with no recognizable currency stays unknown."""
    s = str(s)
    m = (re.search(rf"(?P<cur>US\$|\$|₹|Rs\.?|€|£|[A-Z]{{3}})\s*(?P<n>{_NUM})\s*{_MULT_RX}", s)
         or re.search(rf"(?P<n>{_NUM})\s*{_MULT_RX}\s*(?P<cur>[A-Z]{{3}})\b", s))
    if not m:
        return None
    cur = m.group("cur")
    cur = _CUR.get(cur.upper(), cur.upper())
    if cur not in _CODES:
        return None
    mult = m.group("mult")
    if (mult or "").lower() == "l":            # '1L' is a lakh in rupees and nothing in other money
        mult = "lakh" if cur == "INR" else None
    v = round(_amount(m.group("n"), mult), 2)
    return f"{cur} {int(v) if v == int(v) else v}"


def p_boolean(s, ctx=None):
    t = clean(s).lower()
    return True if t in ("true", "yes", "1") else False if t in ("false", "no", "0") else None


def p_url(s, ctx=None):
    s = str(s).strip()
    m = re.search(r"https?://[^\s<>\"']+", s)
    cand = m.group(0).rstrip(".,;)") if m else s
    u = urls.absolute(ctx.base_url, cand) if ctx and ctx.base_url else (cand if re.match(r"https?://", cand) else None)
    return _keep_url(u)


def _keep_url(u):
    """Drop tracking parameters and fragments but keep the URL as written otherwise."""
    if not u:
        return None
    from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit
    p = urlsplit(u)
    q = urlencode([(k, v) for k, v in parse_qsl(p.query, keep_blank_values=True) if not urls.TRACKING.match(k)])
    return urlunsplit((p.scheme, p.netloc, p.path, q, ""))


PARSERS = {
    "text": p_text, "list": p_list, "datetime": p_datetime, "date": p_date,
    "date_start": p_date_start, "date_end": p_date_end, "number": p_number,
    "integer": p_integer, "money": p_money, "boolean": p_boolean, "url": p_url,
}
DEFAULT_PARSER = {"text": "text", "object": "text", "url": "url", "date": "date", "datetime": "datetime",
                  "number": "number", "integer": "integer", "boolean": "boolean", "list": "list"}


# --- structured values -------------------------------------------------------
def label(v) -> str:
    """A short human label for a text or nested value (used for matching and CSV).
    A place reads as 'Venue, City, Region, Country' so a bare city on another site still matches."""
    if v is None:
        return ""
    if isinstance(v, str):
        return v
    if isinstance(v, list) and any(isinstance(x, dict) for x in v):
        return ", ".join(x for x in map(label, v) if x)
    if isinstance(v, dict) and v.get("price") is not None and not v.get("legalName"):      # an offer reads as what it costs
        return f"{v.get('priceCurrency') or ''} {v['price']}".strip()
    if isinstance(v, dict):
        name = next((str(v[k]) for k in ("name", "legalName", "title", "value")
                     if isinstance(v.get(k), (str, int, float)) and str(v[k]).strip()), "")
        a = v.get("address")
        if isinstance(a, dict):
            a = ", ".join(label(a.get(k)) for k in ("streetAddress", "addressLocality", "addressRegion", "addressCountry") if a.get(k))
        elif a:
            a = label(a)
        return ", ".join(x for x in (name, a) if x) or str(v.get("url") or "")
    return str(v)


def clean_obj(d, depth=0):
    """Trim a nested JSON-LD object to its scalar facts."""
    if not isinstance(d, dict) or depth > 3:
        return None
    out = {}
    for k, v in d.items():
        if k in ("@context", "@id") or v in (None, "", [], {}):
            continue
        if isinstance(v, list):
            v = next((x for x in v if x not in (None, "", {})), None)
        if isinstance(v, dict):
            v = clean_obj(v, depth + 1)
        elif isinstance(v, str):
            v = clean(v)[:500] if k != "@type" and not SCHEMA_URL.fullmatch(v) else bare(v)
        elif isinstance(v, list) or not isinstance(v, (int, float, bool)):
            v = None
        if v not in (None, "", {}):
            out[re.sub(r"^https?://schema\.org/", "", k)] = v
    return out or None


SCHEMA_URL = re.compile(r"https?://schema\.org/\w+")
MAX_MANY = 20
TAGS = re.compile(r"<[a-zA-Z/!][^<>]*>")


def bare(s):
    """'https://schema.org/EventScheduled' -> 'EventScheduled'"""
    return re.sub(r"^https?://schema\.org/", "", s)


def _offers(raw):
    """Each ticket on its own, cheapest first. A summary ('from 10 to 50') stands for them when it lists none."""
    out = []
    for o in raw:
        if isinstance(o, dict) and isinstance(o.get("offers"), (list, dict)) and o["offers"]:
            out += _offers(o["offers"] if isinstance(o["offers"], list) else [o["offers"]])
        elif isinstance(o, dict):
            spec = o.get("priceSpecification")
            spec = spec[0] if isinstance(spec, list) and spec else spec
            o = {**(spec if isinstance(spec, dict) else {}), **o}
            if o.get("price") in (None, "") and o.get("lowPrice") not in (None, ""):
                o = {**o, "price": o["lowPrice"]}
            out.append({k: v for k, v in o.items() if k not in ("seller", "offeredBy", "itemOffered", "priceSpecification", "image")})

    def cost(o):
        n = p_number(o.get("price")) if o.get("price") not in (None, "") else None
        return (n is None, n or 0)
    return sorted(out, key=cost)


def _many(prop, raw, ctx):
    raw = raw if isinstance(raw, list) else [raw]
    out = []
    for x in _offers(raw) if prop.name == "offers" else raw:
        v = clean_obj(x) if isinstance(x, dict) else p_text(x, ctx) if isinstance(x, str) else None
        if isinstance(v, dict) and not set(v) - {"@type"}:
            continue                                    # a kind of thing and nothing about it
        if v and v not in out:
            out.append(v)
    return out[:MAX_MANY] or None


def normalize_value(prop, raw, ctx):
    """Turn what an extractor found into the property's canonical form, or None."""
    if prop.many and prop.kind == "object":
        return _many(prop, raw, ctx)
    if "ImageObject" in prop.accepts:                   # a picture is its address
        raw = next((x for x in raw if x), None) if isinstance(raw, list) else raw
        raw = (raw.get("url") or raw.get("contentUrl") or raw.get("@id")) if isinstance(raw, dict) else raw
        raw = raw[0] if isinstance(raw, list) and raw else raw
        return p_url(raw, ctx) if isinstance(raw, str) and raw.strip() else None
    if isinstance(raw, list) and prop.name == "location":     # a hall and a stream: the hall is where it is
        raw = next((x for x in raw if isinstance(x, dict) and "Virtual" not in str(x.get("@type"))), raw)
    if isinstance(raw, str) and SCHEMA_URL.fullmatch(raw.strip()) and prop.kind in ("text", "boolean"):
        raw = bare(raw.strip())
    if prop.name == "description" and isinstance(raw, str):
        return clean(TAGS.sub(" ", html.unescape(raw)))[:4000] or None
    if isinstance(raw, list) and prop.kind != "list":
        raw = next((x for x in raw if x not in (None, "", {})), None)
    if raw is None or raw == "":
        return None
    kind = prop.kind
    if kind == "object":
        value = clean_obj(raw) if isinstance(raw, dict) else p_text(raw, ctx)
    elif isinstance(raw, dict):
        if kind == "url":
            raw = raw.get("url") or raw.get("@id")
        else:
            raw = label(raw)
        value = PARSERS[DEFAULT_PARSER[kind]](raw, ctx) if raw else None
    elif kind == "list" and isinstance(raw, list):
        value = [clean(x) for x in raw if clean(x)] or None
    elif kind in ("number", "integer", "boolean") and isinstance(raw, (int, float, bool)):
        value = raw if kind != "integer" else int(raw)
    else:
        value = PARSERS[DEFAULT_PARSER[kind]](raw, ctx)
    if value is not None and prop.enum:
        value = next((e for e in prop.enum if str(e).lower() == str(value).lower()), None)
    return value


def to_aware(value: str, end_of_day=False) -> datetime | None:
    """ISO date or datetime -> aware UTC datetime. A date means the end of that day. Naive means UTC."""
    try:
        if len(value) == 10:
            d = datetime.fromisoformat(value).replace(tzinfo=timezone.utc)
            return d + timedelta(days=1) if end_of_day else d
        d = datetime.fromisoformat(value)
        return d if d.tzinfo else d.replace(tzinfo=timezone.utc)
    except (ValueError, TypeError):
        return None


def jdump(v) -> str:
    return json.dumps(v, sort_keys=True, ensure_ascii=False, default=str)
