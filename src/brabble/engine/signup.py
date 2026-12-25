"""How and until when one signs up, read from the record's own page.

A page that takes sign-ups has a button that says so. Where that button leads is the sign-up address; a button that
opens in place makes the page itself the address. Links that belong to the site rather than to the record (its
account page, its header) are passed over, and an address that many records share belongs to none of them.
The closing date is taken only where the page states one: in its structured data, or in a sentence that says entries
close then. Sentences are read for what they say (meaning.py), not matched against set phrasings.
"""
import json
import re
from urllib.parse import urlsplit

from lxml import etree, html as lhtml

from . import meaning
from . import normalize as N
from . import urls

LINK, CLOSES, KIND = "registration_url", "registration_deadline", "deadline_kind"
BY_SUBMITTING = "submission"     # KIND when the only closing date given is the last day to hand work in
SHARED = 3                 # this many differently named records with one address: it is the site's, not theirs
ACT = re.compile(r"\b(register|registration|apply|sign ?up|enrol+|rsvp|participate|join|get (?:your )?tickets?|reserve|take part|buy tickets?)\b", re.I)
NOT_ACT = re.compile(r"newsletter|log ?in|sign ?in|discord|slack|telegram|whats ?app|mailing|communit|sponsor|partner|mentor|volunteer|judge|speaker|"
                     r"organi[sz]e |host |closed|ended|wait ?list|details|\bcodes?\b|credits|\?|^\W*\d*\W*(?:how|who|what|where|when|why|do|does|can|is|are) |terms|privacy|free account|create (?:an )?account|for (?:business|employers|colleges)", re.I)
ACCOUNT = re.compile(r"/(log-?in|sign-?in|sign-?up|auth|accounts?|users?/(?:sign|register|log)\w*|registration/(?:student|employer|user)\w*|l/)(?:[/?#]|$)", re.I)
FIRM = re.compile(r"\b(register|registration|apply|rsvp|tickets?)\b", re.I)
PLAIN = set("now here to on the a an at in for site website page official organiser organizer s opens new tab window today your my free as via this event online".split())
CHAT = re.compile(r"(^|\.)(t\.me|telegram\.\w+|discord\.\w+|discordapp\.com|whatsapp\.com|slack\.com|instagram\.com|linkedin\.com|facebook\.com|x\.com|twitter\.com|youtube\.com)$", re.I)
PICTURE = re.compile(r"^https?://(?:img|images?)\d*\.|\.(?:png|jpe?g|gif|webp|svg|avif|ico)(?:[?#]|$)", re.I)      # a banner, not a place to sign up
def button(root, url):
    """(address, what the button says) or (None, None). `root` is the parsed page at `url`."""
    best = None
    about = set(re.findall(r"\w+", " ".join(t.text_content() for t in root.xpath("//title | //h1")).lower())) | PLAIN
    for el in root.xpath("//*[(self::div or self::span) and (@role='button' or contains(@class, 'btn') or contains(@class, 'button')) and not(.//a or .//button or ancestor::a or ancestor::button or ancestor::footer or ancestor::nav)] | //a[not(ancestor::footer)] | //button[not(ancestor::footer or ancestor::nav)] | //input[@type='submit' and not(ancestor::footer or ancestor::nav)]"):
        text = " ".join((el.text_content() if el.tag != "input" else el.get("value") or "").split())
        if not 2 < len(text) <= 45 or not ACT.search(text) or NOT_ACT.search(text):
            continue
        if len([w for w in re.findall(r"\w+", ACT.sub(" ", text).lower()) if w not in about]) > 2:
            continue                                                          # names something this page is not about: an advert
        href = (el.get("href") or "").strip()
        if el.tag != "a" or not href or href.startswith(("#", "javascript:")):
            to, rank = url, 2                                                 # opens in place
        else:
            to = urls.absolute(url, href)
            if not to or not to.startswith("http") or ACCOUNT.search(to) or PICTURE.search(to) or (urls.is_generic(to) and urls.host(to) == urls.host(url)):
                continue
            here, there = urlsplit(url), urlsplit(to)
            away = urls.host(to) != urls.host(url)
            under = there.path.startswith(here.path.rstrip("/") + "/") or there.path == here.path
            if not away and not under and not re.search(r"regist|appl|sign|join|snap|go|out|redirect", there.path, re.I):
                continue                                                      # another page of the same site, about something else
            if away and (CHAT.search(urls.host(to)) or not (FIRM.search(text) or len(text.split()) <= 3)):
                continue                                                      # 'Sign up for <a sponsor's product>'
            rank = 3 if away or under else 1
            if el.xpath("boolean(ancestor::nav)"):
                if not FIRM.search(text):
                    continue
                rank = 1
            if not away:
                to = url if there.path.rstrip("/") == here.path.rstrip("/") else to.split("?")[0]
        rank += 0.5 * bool(FIRM.search(text))
        if best is None or rank > best[0]:
            best = (rank, to, text)
    return (N._keep_url(best[1]), best[2]) if best else (None, None)


OFFICIAL = re.compile(r"^\W*(?:visit|(?:(?:visit|view|go to|open|see|explore) )?(?:the |our )?(?:official |event |organi[sz]er'?s? )*(?:web ?site|site|web ?page|event page))\b(?: (?:for|of|to) .{1,40})?\W*$", re.I)
WIDGET = re.compile(r"(^|\.)(youtube(-nocookie)?|vimeo|google\w*|gstatic|doubleclick|recaptcha|stripe|spotify|calendly|cloudflare|openstreetmap|mapbox|apple|disqus|hotjar|hubspot|facebook|twitter|instagram|linkedin|tiktok|soundcloud|adnxs|criteo)\.[a-z.]+$", re.I)


def official(root, url):
    """(address, how it is given) of the organiser's own site, on a page that only lists the record: a link that
    says so, or that site shown inside this page. (None, None) if there is none, or more than one could be it."""
    def outside(to):
        return to and to.startswith("http") and urls.host(to) != urls.host(url) and not (CHAT.search(urls.host(to)) or WIDGET.search(urls.host(to)) or PICTURE.search(to))
    said = {}
    for a in root.xpath("//a[@href][not(ancestor::footer or ancestor::nav or ancestor::header)]"):
        text, to = " ".join(a.text_content().split()), urls.absolute(url, a.get("href").strip())
        if len(text) <= 60 and OFFICIAL.match(text) and outside(to):
            said.setdefault(urls.url_key(to), (to, text))
    if not said:
        for f in root.xpath("//iframe[@src]"):
            to = urls.absolute(url, f.get("src").strip())
            if outside(to):
                said.setdefault(urls.url_key(to), (to, "its own site, shown inside this page"))
    if len(said) != 1:
        return None, None
    to, how = next(iter(said.values()))
    return N._keep_url(to), how


def closes(root, page, read):
    """(closing date, where it says so) or (None, None). `read(text)` turns what the page says into a date."""
    for m in re.finditer(r"<script[^>]*ld\+json[^>]*>(.*?)</script>", page, re.I | re.S):
        try:
            data = json.loads(m[1], strict=False)
        except ValueError:
            continue
        found = []
        for node in _events(data):
            if node.get("registrationDeadline"):
                return read(str(node["registrationDeadline"])), "registrationDeadline"
            offers = node.get("offers")
            for o in offers if isinstance(offers, list) else [offers]:
                for k in ("availabilityEnds", "validThrough"):
                    if isinstance(o, dict) and isinstance(o.get(k), str) and read(o[k]):
                        found.append((read(o[k]), k))
                        break
        if found:
            return max(found)
    return next(((d, said) for d, what, said in meaning.days(root, read) if what == "entries_close"), (None, None))


SCHEDULE = re.compile(r"^\W*(?:view |see |full |event )?(?:schedule|dates|timeline|key dates|important dates)\W*$", re.I)


def hand_in(root, read):
    """(last day to hand work in, where it says so) or (None, None): asked only when no closing date for entries is
    given, for events one joins by handing something in."""
    return next(((d, said) for d, what, said in meaning.days(root, read) if what == "hand_in_closes"), (None, None))


def schedule_link(root, url):
    """The record's own page of dates, if it links one."""
    for a in root.xpath("//a[@href]"):
        to = urls.absolute(url, a.get("href"))
        if to and urls.host(to) == urls.host(url) and SCHEDULE.match(" ".join(a.text_content().split())) and urls.url_key(to) != urls.url_key(url):
            return to
    return None


def _events(data):
    if isinstance(data, list):
        for x in data:
            yield from _events(x)
    elif isinstance(data, dict):
        if "startDate" in data or "registrationDeadline" in data:
            yield data
        yield from _events(data.get("@graph") or [])


def parse(body):
    try:
        text = body if isinstance(body, str) else body.decode("utf-8", "replace")
        return lhtml.fromstring(re.sub(r"[\x00-\x08\x0b\x0c\x0e-\x1f\x7f]", "", text))     # control characters break lxml later
    except (etree.ParserError, ValueError):
        return None
