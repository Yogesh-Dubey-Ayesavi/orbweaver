"""What a person's corrections teach. They are given as a snapshot: the records as they came out, put right by hand.

Each wrong value is a lesson about its property, not a verdict on the record:

  a value that was read from the wrong place   where on the page the right one stands, learned for the site (`trace`)
  a choice (a property with an enum)           which choice fits, told by the meaning of the record, from the examples (`Chooser`)
  a record that does not belong                an example for the filter that sorts by meaning
  whatever the reason                          the corrected record itself stays corrected, until its page says something new

All of it is kept in one file beside the recipe, `<name>.learned.json`: keep it with the recipe, delete it to forget.
"""
import json
import re
from collections import Counter

import numpy as np

from brabble.engine import kinds
from brabble.engine import normalize as N

FEW = 3             # a choice needs this many examples before it is told from them
ENOUGH = .8         # and so many of the examples, each judged by the others, must come out right


def same(a, b):
    """Do two values say the same? Spacing, case and 5 against 5.0 make no difference."""
    if a in (None, "", []) or b in (None, "", []):
        return a in (None, "", []) and b in (None, "", [])
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return a == b
    flat = lambda v: " ".join(str(v).split()).casefold()      # noqa: E731
    return flat(a) == flat(b)


def about(fields, name, prop):
    """The record in words, without the property to be told."""
    said = [N.label(fields.get(name))] + [f"{N.label(v)}" for k, v in sorted(fields.items()) if k not in (name, prop, "url") and v not in (None, "", []) and not isinstance(v, (int, float, bool))
                                          and not re.match(r"https?://|\d{4}-\d\d-\d\d|[A-Z]{3} \d", str(v))]
    return ". ".join(x for x in said if x)[:500]


class Chooser:
    """Picks a value of an enum by how close the record lies to the examples of each."""
    def __init__(self, profile, prop, examples):
        self.p, self.prop = profile, prop
        self.told = [(t, v) for t, v in examples if t]
        self._at = None

    def _points(self, texts):
        return kinds.Reader.get(self.p).points(texts)

    def _ready(self):
        if self._at is None:
            self.names = [v for v in self.p.schema.props[self.prop].enum if v is not None]
            self._at = self._points([t for t, _ in self.told])
            self._seeds = self._points([f"{v}" for v in self.names])
            self._is = np.array([self.names.index(v) for _, v in self.told])
        return self._at

    def _pick(self, point, leave=None):
        near = self._ready() @ point
        if leave is not None:
            near[leave] = -9
        score = []
        for i in range(len(self.names)):
            of_it = np.sort(near[(self._is == i) & (near > -5)])[::-1][:3]
            seed = float(self._seeds[i] @ point)
            score.append((of_it.sum() + seed * .5) / (len(of_it) + .5) if len(of_it) else seed - .05)
        return self.names[int(np.argmax(score))]

    def choose(self, fields):
        text = about(fields, self.p.name_field, self.prop)
        return self._pick(self._points([text])[0]) if text else None

    def tested(self):
        """How many examples come out right when each is judged by the others alone."""
        at = self._ready()
        return sum(self._pick(at[i], leave=i) == v for i, (_, v) in enumerate(self.told))


class Lessons:
    def __init__(self, path):
        self.path = path
        d = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else {}
        self.records = d.get("records", {})          # address -> {"right": {...}, "was": {...}, "wanted": bool}
        self.places = d.get("places", {})            # property -> {"use": [...], "not": [...], "labels": [...]}
        self.choices = d.get("choices", {})          # property -> "fill" what is missing, or "decide" always
        self._choosers = {}

    def save(self):
        part = self.path.with_suffix(".part")
        part.write_text(json.dumps({"records": self.records, "places": self.places, "choices": self.choices}, indent=1, ensure_ascii=False, sort_keys=True) + "\n", encoding="utf-8")
        part.replace(self.path)

    # ---- into the profile ---------------------------------------------------------------------
    def judged(self, name):
        """The examples for the filter: every record that was looked at, wanted or not."""
        return [{"text": kinds.text_of(r["right"], name), "wanted": r["wanted"]} for r in self.records.values() if r["right"].get(name)]

    def into(self, rules):
        for prop, p in self.places.items():
            if prop in rules:
                rules[prop].update(columns=p.get("use", []), not_columns=p.get("not", []), labels=p.get("labels", []))

    def chooser(self, profile, prop):
        if prop not in self._choosers:
            self._choosers[prop] = Chooser(profile, prop, [(about(r["right"], profile.name_field, prop), r["right"][prop]) for r in self.records.values()
                                                           if r["wanted"] and r["right"].get(prop) in profile.schema.props[prop].enum and r["right"].get(prop) is not None])
        return self._choosers[prop]

    def settle(self, profile, fields):
        """Put what was learned into one record. Returns the properties it changed."""
        changed = set()

        def put(prop, v):
            if not same(fields.get(prop), v):
                changed.add(prop)
                fields.pop(prop, None) if v is None else fields.__setitem__(prop, v)
        fixed = self.records.get(fields.get("url") or "") or {"was": {}, "right": {}}
        for prop, how in self.choices.items():
            stands = prop in fixed["right"] and prop not in fixed["was"]           # looked at and found right
            if prop in profile.schema.props and not stands and (how == "decide" or fields.get(prop) is None):
                v = self.chooser(profile, prop).choose(fields)
                if v:
                    put(prop, v)
        for prop, was in fixed["was"].items():          # as corrected, unless its page says something new since
            right = fixed["right"].get(prop)
            if prop in profile.schema.props and (prop in self.choices or profile.schema.props[prop].enum or same(fields.get(prop), was)):
                put(prop, right)
        return changed

    # ---- from a corrected snapshot -------------------------------------------------------------
    def take(self, given, before):
        """`given`: records as they should be. `before`: address -> the record as it came out; a record that is not there is an
        example made by hand, right in all it says. Returns {property: how many were changed}."""
        changed = Counter()
        for r in given:
            url, wanted = r["url"], r.get("wanted", True)
            right = {k: v for k, v in r.items() if k != "wanted"}
            old = before.get(url)
            kept = self.records.get(url, {"was": {}})
            was = {k: v for k, v in kept["was"].items() if k in right}
            if old is not None:
                for k in right:
                    if k != "url" and not same(right[k], old.get(k)):
                        was.setdefault(k, old.get(k))
                        changed[k] += 1
                changed["wanted"] += wanted != old.get("wanted", True)
            self.records[url] = {"right": right, "was": was, "wanted": wanted}
        self._choosers = {}
        return changed

    def learn_choices(self, profile):
        """Which enums can be told from the examples now, by testing. {property: what came of it}"""
        out = {}
        for prop, spec in profile.schema.props.items():
            if not spec.enum:
                continue
            seen = [(u, r) for u, r in self.records.items() if r["wanted"] and prop in r["right"]]
            first = sum(same(r["was"].get(prop, r["right"][prop]), r["right"][prop]) for _, r in seen)
            c, per = self.chooser(profile, prop), Counter(r["right"][prop] for _, r in seen if r["right"][prop] is not None)
            row = out[prop] = {"checked": len(seen), "right_before": first, "right_after": first}
            if first == len(seen) and prop not in self.choices:
                continue
            if sum(n >= FEW for n in per.values()) < 2:
                row["note"] = f"needs at least {FEW} examples each of two or more choices"
                continue
            tested, blank = c.tested(), sum(r["right"][prop] is None for _, r in seen)
            if tested < ENOUGH * len(c.told):
                row["note"] = f"not learned: only {tested} of {len(c.told)} examples could be told from the others; more examples may help"
                self.choices.pop(prop, None)
                continue
            missing = [r for _, r in seen if r["was"].get(prop, r["right"][prop]) is None]
            self.choices[prop] = "decide" if tested > first else "fill"
            row["right_after"] = tested if tested > first else first
            row["note"] = "chosen by meaning, from your examples" if tested > first else "chosen by meaning where the site says nothing"
            if blank and not missing:
                row["note"] += f"; {blank} that should stay empty may be filled"
        return out
