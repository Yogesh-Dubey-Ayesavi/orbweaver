"""The door to the directory: a record is listed only if it is the right kind of thing and says what matters.

Set in the profile under `admission`:
  strict     true: the record must prove its category, by its own words, by its own page, or by standing in a
             list whose records mostly do. Being found by a search for the category proves nothing.
  must_have  fields without which a record is never listed
  one_of     groups of fields; at least one of each group must be there
  important  fields that make a listing worth reading; it needs at least `min_important` of them
  block      words that keep a record out whatever else it says
  max_ahead  a first day further off than this is a typing error, not a plan
A field counts only if it tells a reader something: 'Join Foo' is no description of Foo, a bare link no location.
What does not pass is held: kept out of every export and out of its site's score, with the reason. It is judged
again after each run, so a missing fact found later lets it in, and a rule made stricter trims what is there.
"""
import json
import re
from collections import Counter
from datetime import datetime, timezone

from . import kinds, match, score, signup
from . import normalize as N
from .store import J

IS_A = re.compile(r"\b(?:is|are) (?:an?|the|our) ([^.!?\n]{3,90})", re.I)      # how a text says what the thing is
PLACEHOLDER = {"test", "untitled", "tba", "tbd", "none", "null", "demo", "sample", "comingsoon"}
MIN_WORDS = 5
OTHER_YEAR = 270           # days between closing and starting
CATEGORY = "_category"          # key in an observation's evidence: how a harvest saw the category proven


def empty(profile, canonical, field):
    """Nothing there, or nothing a reader learns from."""
    v = canonical.get(field)
    if v in (None, "", [], {}):
        return True
    if isinstance(v, dict):
        return not match.says(v).strip()
    if field == "description":            # what is left of it without the name and the host it repeats
        known = {t for f in (profile.name_field, "organizer") for t in match.fold(match.says(canonical.get(f))).split()}
        return len([t for t in re.findall(r"\w+", str(v).lower()) if match.fold(t) not in known]) < MIN_WORDS
    return False


def unset(canonical):
    """The host has not said when it is held, but has said until when one can register: that can be listed as such."""
    return bool(canonical.get("date_status")) and not canonical.get("startDate") and (bool(canonical.get(signup.CLOSES)) or canonical.get("deadline_status") == "not_announced")


def promised(profile, canonical, field):
    """The page itself says this fact is still to come."""
    later = (profile.rules.get(field) or {}).get("later")
    return bool(later) and not canonical.get(field) and canonical.get(later["status"]) == "not_announced"


def sound(profile, canonical):
    """It fits the schema; a first day not announced yet is not a mistake in the record."""
    return not [e for e in profile.schema.validate(canonical) if not (unset(canonical) and "'startDate' is a required" in e)]


def judge(profile, canonical, observations, now=None):
    """Reasons to hold this record back; empty when it may be listed."""
    rules, why = profile.admission, []
    blank = lambda f: empty(profile, canonical, f)      # noqa: E731
    why += [f"no {f}" for f in rules["must_have"] if blank(f) and not (f == "startDate" and unset(canonical)) and not (f != "startDate" and promised(profile, canonical, f))]
    why += [f"no {' or '.join(g)}" for g in rules["one_of"] if all(map(blank, g))]
    has = sum(1 for f in rules["important"] if not blank(f) or promised(profile, canonical, f))
    if has < rules["min_important"]:
        why.append(f"only {has} of the important fields, {rules['min_important']} needed")
    first = N.to_aware(str(canonical.get("startDate"))) if rules["max_ahead"] and canonical.get("startDate") else None
    if first and first > (now or datetime.now(timezone.utc)) + score.age(rules["max_ahead"]):
        why.append("starts too far ahead to be real")
    shut = N.to_aware(str(canonical.get(signup.CLOSES))) if canonical.get(signup.CLOSES) else None
    if first and shut and (first - shut).days > OTHER_YEAR:
        why.append("its closing date belongs to another year")
    name = N.label(canonical.get(profile.name_field))
    if any(re.search(rf"\b{re.escape(w)}\b", name, re.I) for w in rules["block"]):
        why.append("blocked word in its name")
    if re.search(r"cancel|postpone", str(canonical.get("eventStatus") or ""), re.I):
        why.append("called off by its host")
    bare = re.sub(r"[\W\d_]+", "", name).lower()
    if not blank(profile.name_field) and (len(bare) < 3 or bare in PLACEHOLDER or any(rx.fullmatch(name.strip()) for rx in _eyes(profile).ex.include)):
        why.append("no real name")
    if kinds.of(profile):
        kind, doubt = kinds.of(profile).tell(canonical, profile.name_field)
        why += [doubt] if doubt else []
    if rules["strict"] and profile.discovery["include"]:
        doubt = category_doubt(profile, canonical, observations, name)
        if doubt:
            why.append(doubt)
    return why


def name_kind(profile, canonical):
    """Write down which of the profile's kinds the record is."""
    eyes = kinds.of(profile)
    if eyes and eyes.field:
        kind, _ = eyes.tell(canonical, profile.name_field)
        canonical.pop(eyes.field, None)
        if kind:
            canonical[eyes.field] = kind


def category_doubt(profile, canonical, observations, name):
    eyes = _eyes(profile)
    about = [m for rx in eyes.ex.include for m in rx.finditer(name)]
    if about:
        # what comes last in a name says what the thing is: a 'grant workshop' is a workshop, a 'workshop grant' a grant
        after = re.split(r"[:|(\[,–—]| - | @ | at | by | with | for | in ", name[about[-1].end():])[0]
        return "about the category, not one itself" if any(rx.search(after) for rx in eyes.doubts) else None
    if any(rx.search(name) for rx in eyes.doubts):
        return "its name says it is something else"
    about = eyes.about(canonical)
    if any(rx.search(m[1]) for m in IS_A.finditer(about[:600]) for rx in eyes.doubts) and not any(
            rx.search(m[1]) for m in IS_A.finditer(about[:600]) for rx in eyes.ex.include):
        return "its description says it is something else"
    if eyes.on_topic(canonical, {}, False):
        return None
    if len(about) > 200 and not eyes.signs(canonical, {}):
        return "describes itself at length and never says it is one"
    if any(CATEGORY in o["evidence"] for o in observations):
        return None
    for o in observations:          # a source the user declared to hold nothing else
        src = profile.source_for(o["lead_url"]) if o["lead_url"] else None
        if src and src.get("include") == []:
            return None
    return "nothing shows it is the right category"


def _eyes(profile):
    if not hasattr(profile, "_eyes"):
        from .learn import Site
        profile._eyes = Site(profile, None)
    return profile._eyes


def review(conn, profile):
    """Judge every current record again by today's rules. {"listed", "held", "trimmed", "let_in"}"""
    n = Counter()
    obs, eyes = {}, kinds.of(profile)
    if eyes:
        eyes.load(conn)
    for o in conn.execute("SELECT o.entity_id, o.lead_url, o.evidence FROM observations o JOIN entities e ON e.id=o.entity_id "
                          "WHERE e.profile=%s AND e.status='active'", (profile.name,)):
        obs.setdefault(o["entity_id"], []).append(o)
    for e in conn.execute("SELECT id, canonical, published, held FROM entities WHERE profile=%s AND status='active'", (profile.name,)).fetchall():
        was = e["canonical"].copy()
        name_kind(profile, e["canonical"])
        why = judge(profile, e["canonical"], obs.get(e["id"], []))
        ok = not why and sound(profile, e["canonical"])
        if ok != e["published"] or why != (e["held"] or []) or was != e["canonical"]:
            conn.execute("UPDATE entities SET published=%s, held=%s, canonical=%s WHERE id=%s", (ok, why, J(e["canonical"]), e["id"]))
        n["listed" if ok else "held"] += 1
        n["trimmed"] += e["published"] and not ok
        n["let_in"] += ok and not e["published"]
    if eyes:
        eyes.save(conn)
    return n


def report(conn, profile, examples=5):
    """[(reason, how many, some names)] for what is held now."""
    out = {}
    for e in conn.execute("SELECT canonical, held FROM entities WHERE profile=%s AND status='active' AND NOT published ORDER BY id", (profile.name,)):
        for why in e["held"] or ["does not fit the schema"]:
            out.setdefault(why, []).append(N.label(e["canonical"].get(profile.name_field)) or json.dumps(e["canonical"])[:40])
    return sorted(((k, len(v), v[:examples]) for k, v in out.items()), key=lambda x: -x[1])
