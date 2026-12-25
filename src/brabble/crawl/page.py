"""Pull a title and date evidence out of a fetched event page."""
import re

from lxml import html

import mapsee_ingest_jsonld as mapsee

_MONTH = r"(?:Jan(?:uary)?|Feb(?:ruary)?|Mar(?:ch)?|Apr(?:il)?|May|Jun(?:e)?|Jul(?:y)?|Aug(?:ust)?|Sep(?:tember)?|Oct(?:ober)?|Nov(?:ember)?|Dec(?:ember)?)"
_DAY = r"\d{1,2}(?:st|nd|rd|th)?"
_SPAN = rf"{_DAY}(?:\s*[-–—]\s*{_DAY})?"
DATE_RX = re.compile(rf"\b(?:{_MONTH}\s+{_SPAN}|{_SPAN}\s+{_MONTH})(?:,?\s+20\d\d)?\b", re.I)
_NOISE = "//script|//style|//noscript|//nav|//footer|//svg|//form"


def summarize(body: bytes) -> dict:
    """Title, date evidence and whether the page is usable as a candidate.

    Dates are evidence from the page, not verified deadlines.
    """
    text = body.decode("utf-8", "replace")
    event = next((e for e in mapsee._page_events(text) if e.get("name") and e.get("startDate")), None)
    doc = html.fromstring(text)
    for el in doc.xpath(_NOISE):
        el.drop_tree()
    plain = " ".join(" ".join(doc.xpath("//body//text()")).split())
    title = doc.xpath("string(//title)").strip() or doc.xpath("string(//h1)").strip() or plain[:55]
    m = DATE_RX.search(plain)
    date = event["startDate"] if event else (m.group() if m else None)
    return {
        "title": event["name"] if event else title,
        "date_evidence": date,
        "structured": bool(event),
        "readable": bool(event or (m and title and len(plain) > 100)),
        "body_characters": len(plain),
    }
