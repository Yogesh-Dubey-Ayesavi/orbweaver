"""A recipe: what to collect, from where, in one short YAML file.

    name: student-offers
    find: Discounts and free plans that students can claim.
    skip: [News articles, Job openings]                  # optional: what sits beside them and is not wanted
    sources: [https://example.com/students]
    fields:
      name: What is being offered                        # a sentence is enough
      discount: {is: How much is taken off, also: [saving, you save]}
      price: {is: What it costs after the discount, type: money}
      ends: {is: The last day to claim it, type: date}
    need: [name, discount]                               # without these a record is held back
    until: ends                                          # past this day a record is taken off the list

`build` turns it into a profile of the engine (docs/discovery-engine.md), which has many more settings.
"""
import re
from pathlib import Path

import yaml

from brabble.engine import proxy as proxies
from brabble.engine.profile import ProfileError, build_profile

TYPES = {"text": {"type": "string"}, "number": {"type": "number"}, "money": {"type": "string"}, "date": {"type": "string", "format": "date"},
         "time": {"type": "string", "format": "date-time"}, "link": {"type": "string", "format": "uri"}, "yes_no": {"type": "boolean"},
         "list": {"type": "array", "items": {"type": "string"}}}
KEYS = {"name", "find", "skip", "sources", "fields", "need", "until", "same", "robots", "every", "new_per_run", "timezone", "proxy", "no_proxy"}
FIELD_KEYS = {"is", "type", "also", "not", "one_of"}
RESERVED = {"url", "registration_url", "registration_deadline", "deadline_kind", "date_status", "deadline_status", "edition"}      # the engine gives these a meaning


class RecipeError(ValueError):
    """Everything wrong with a recipe, at once and in plain words."""
    def __init__(self, problems):
        self.problems = list(problems)
        super().__init__("\n".join(self.problems))


def read(source):
    """A recipe as a mapping, from a mapping, a file, or the YAML text itself. Returns (mapping, the folder it is in)."""
    if isinstance(source, dict):
        return source, Path(".")
    if isinstance(source, Path) or "\n" not in str(source):
        path = Path(source)
        if not path.is_file():
            raise RecipeError([f"no such recipe: {path}"])
        text, base = path.read_text(encoding="utf-8"), path.parent
    else:
        text, base = source, Path(".")
    try:
        return yaml.safe_load(text), base
    except yaml.YAMLError as e:
        raise RecipeError(["not valid YAML: " + " ".join(str(e).split())[:300]]) from e


def _words(v):
    return isinstance(v, list) and all(isinstance(x, str) and x.strip() for x in v)


def check(r):
    """Every problem in a recipe; empty when it can be run."""
    if not isinstance(r, dict):
        return ["a recipe is a list of settings such as 'name:', 'sources:' and 'fields:'"]
    out = [f"{k}: not a setting (there are {', '.join(sorted(KEYS))})" for k in r if k not in KEYS]
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,60}", str(r.get("name") or "")):
        out.append("name: needed; small letters, digits, '-' and '_', starting with a letter")
    if not isinstance(r.get("find"), str) or not r["find"].strip():
        out.append("find: needed; say in a sentence what you are looking for")
    if not _words(r.get("skip", [])):
        out.append("skip: a list of sentences")
    if not _words(r.get("sources")) or not r["sources"] or not all(re.match(r"https?://[^\s/]+", s) for s in r["sources"]):
        out.append("sources: needed; a list of web addresses starting with http:// or https://")
    fields = r.get("fields")
    if not isinstance(fields, dict) or not fields:
        return out + ["fields: needed; each a name and a sentence saying what it is"]
    if not {"name", "title"} & set(fields):
        out.append("fields: one of them must be 'name' or 'title': what a record is called")
    for k, f in fields.items():
        if not re.fullmatch(r"[a-z][a-z0-9_]{0,40}", str(k)):
            out.append(f"fields.{k}: small letters, digits and '_' only")
        elif k in RESERVED:
            out.append(f"fields.{k}: this name is taken" + (" (every record has its link already)" if k == "url" else ""))
        if isinstance(f, str) and f.strip():
            continue
        if not isinstance(f, dict) or not isinstance(f.get("is"), str) or not f["is"].strip():
            out.append(f"fields.{k}: say what it is, in a sentence or with 'is:'")
            continue
        out += [f"fields.{k}: '{x}' stands alone after a comma: put the sentence in quotes" if v is None else
                f"fields.{k}.{x}: not a setting (there are {', '.join(sorted(FIELD_KEYS))})" for x, v in f.items() if x not in FIELD_KEYS]
        if f.get("type", "text") not in TYPES:
            out.append(f"fields.{k}.type: one of {', '.join(TYPES)}")
        if "one_of" in f and (not _words(f["one_of"]) or not f["one_of"] or "type" in f):
            out.append(f"fields.{k}.one_of: a list of the values it can have, without a type")
        out += [f"fields.{k}.{x}: a list of names" for x in ("also", "not") if not _words(f.get(x, []))]
    for k in ("need", "same"):
        v = r.get(k, [])
        out += [f"{k}: a list of field names"] if not _words(v) else [f"{k}: '{x}' is not one of the fields" for x in v if x not in fields]
    if r.get("until") is not None:
        f = fields.get(r["until"]) if isinstance(r["until"], str) else None
        if not isinstance(f, dict) or f.get("type") not in ("date", "time"):
            out.append("until: the name of a field whose type is date or time")
    if r.get("robots", "follow") not in ("follow", "ignore"):
        out.append("robots: follow or ignore")
    for k, sound in (("proxy", proxies.sound), ("no_proxy", proxies.hosts)):
        try:
            sound(r.get(k))
        except proxies.ProxyError as e:
            out.append(f"{k}: {str(e).split(': ', 1)[-1]}")
    n = r.get("new_per_run", 0)
    if not isinstance(n, int) or isinstance(n, bool) or n < 0:
        out.append("new_per_run: a whole number; 0 for all there are")
    if not re.fullmatch(r"[1-9]\d*[mhd]", str(r.get("every", "24h"))):
        out.append("every: a time such as 6h or 1d")
    return out


def build(source, base=None):
    """The engine's profile for a recipe. RecipeError lists everything that is wrong with it."""
    r, at = read(source)
    base = Path(base) if base else at
    problems = check(r)
    if problems:
        raise RecipeError(problems)
    fields = {k: {"is": f} if isinstance(f, str) else f for k, f in r["fields"].items()}
    called = "name" if "name" in fields else "title"
    props, rules = {}, {}
    for k, f in fields.items():
        props[k] = {"type": "string", "enum": list(f["one_of"])} if "one_of" in f else dict(TYPES[f.get("type", "text")])
        rule = rules[k] = {"means": f["is"], "aliases": [k.replace("_", " "), *f.get("also", [])], "not_keys": list(f.get("not", []))}
        if f.get("type") == "money":
            rule["parser"] = "money"
        if "one_of" in f:
            rule["map"] = {r"\b" + re.escape(v) + r"\b": v for v in f["one_of"]}
    props["url"] = {"type": "string", "format": "uri"}
    need = list(dict.fromkeys([called, *r.get("need", [])]))
    spec = {
        "name": r["name"], "version": 1,
        "schema": {"json_schema": {"type": "object", "properties": props, "required": [called], "additionalProperties": False}},
        "sources": [{"url": u, "include": []} for u in dict.fromkeys(r["sources"])],
        "fields": rules,
        "deduplication": {"name_field": called, "strong_keys": [["url"]] + ([list(r["same"])] if r.get("same") else [])},
        "expiration": {"undated": "keep", **({"field": r["until"]} if r.get("until") else {})},
        "admission": {"must_have": need},
        "schedule": {"harvest_every": str(r.get("every", "24h"))},
        "crawl": {"respect_robots": r.get("robots", "follow") == "follow", "aim": r.get("new_per_run", 0), "repair": "now",
                  "give_up_after": 5, "proxy": r.get("proxy"), "no_proxy": r.get("no_proxy"), **({"default_timezone": r["timezone"]} if r.get("timezone") else {})},
    }
    if r.get("skip"):
        spec["kinds"] = {"field": None, "types": {"wanted": {"wanted": r["find"]}, "not_wanted": list(r["skip"])}, "examples": f"{r['name']}.votes.jsonl"}
    try:
        return build_profile(spec, base, path=base / f"{r['name']}.yaml")
    except ProfileError as e:
        raise RecipeError([p.split(": ", 1)[-1] for p in e.problems]) from e
