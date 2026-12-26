"""A recipe: what to collect, from where, in one short YAML file. What a record looks like is said in JSON Schema
(json-schema.org, draft 2020-12), the language OpenAPI describes its data in.

    name: student-offers
    find: Discounts and free plans that students can claim.
    skip: [News articles, Job openings]                  # optional: what sits beside them and is not wanted
    sources: [https://example.com/students]
    schema:                                              # or {$ref: "openapi.yaml#/components/schemas/Offer"}
      type: object
      required: [name, discount]                         # without these a record is held back
      properties:
        name: {type: string, description: What is being offered}
        discount: {type: string, description: How much is taken off, x-also-called: [saving, you save]}
        price: {type: string, format: money, description: What it costs after the discount}
        level: {type: string, enum: [student, teacher], description: Who can claim it}
        ends: {type: string, format: date, description: The last day to claim it}
    until: ends                                          # past this day a record is taken off the list

`x-also-called` and `x-not` are the only additions; JSON Schema and OpenAPI leave names starting with x- for that.
`recipe.schema.json` describes the file itself, for editors. `build` turns a recipe into a profile of the engine
(docs/discovery-engine.md), which has many more settings.
"""
import json
import re
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator
from jsonschema.exceptions import SchemaError

from brabble.engine import proxy as proxies
from brabble.engine.profile import ProfileError, build_profile

from .lessons import Lessons

KEYS = {"name", "find", "skip", "sources", "schema", "until", "same", "robots", "every", "new_per_run", "timezone", "proxy", "no_proxy"}
TYPES = {"string", "number", "integer", "boolean", "array"}
FORMATS = {"date", "date-time", "uri", "money"}                     # money is ours: "USD 12.50"; the others are JSON Schema's
ALSO, NOT = "x-also-called", "x-not"
WORDS = {"type", "description", "enum", "format", "items", "title", "default", "examples", "example", "const", "pattern", "minLength", "maxLength",
         "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minItems", "maxItems", "uniqueItems", "deprecated", "readOnly",
         "writeOnly", "nullable", "$comment", "$ref"}
RESERVED = {"url", "registration_url", "registration_deadline", "deadline_kind", "date_status", "deadline_status", "edition", "wanted"}      # these have a meaning already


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


def _load(path):
    text = path.read_text(encoding="utf-8")
    return json.loads(text) if path.suffix == ".json" else yaml.safe_load(text)


def _follow(node, doc, base, depth=0):
    """`node`, or what its $ref leads to: a place in the same document (#/...) or in a file beside the recipe."""
    if not isinstance(node, dict) or "$ref" not in node:
        return node, doc, base
    ref, (file, _, at) = node["$ref"], str(node["$ref"]).partition("#")
    try:
        if file:
            doc, base = _load(base / file), (base / file).parent
        found = doc
        for step in at.strip("/").split("/") if at.strip("/") else []:
            found = found[step.replace("~1", "/").replace("~0", "~")]
    except (OSError, ValueError, KeyError, IndexError, TypeError, yaml.YAMLError) as e:
        raise RecipeError([f"schema: '{ref}' leads nowhere"]) from e
    if depth > 9:
        raise RecipeError([f"schema: '{ref}' leads in a circle"])
    rest = {k: v for k, v in node.items() if k != "$ref"}
    return _follow({**found, **rest} if rest and isinstance(found, dict) else found, doc, base, depth + 1)


def shape(r, base="."):
    """The recipe's schema with every $ref followed."""
    top, doc, at = _follow(r.get("schema"), r, Path(base))
    if not isinstance(top, dict) or not isinstance(top.get("properties"), dict):
        return top
    return {**top, "properties": {k: _follow(p, doc, at)[0] for k, p in top["properties"].items()}}


def _type(p):
    """The one type a property has, besides null."""
    t = [x for x in p["type"] if x != "null"] if isinstance(p.get("type"), list) else [p.get("type")]
    return t[0] if len(t) == 1 else None


def _check_schema(s):
    if not isinstance(s, dict) or not isinstance(s.get("properties"), dict) or not s["properties"]:
        return ["schema: needed; a JSON Schema of type object whose 'properties' say what to take from each item"]
    out, fields = [], s["properties"]
    if s.get("type", "object") != "object":
        out.append("schema.type: must be object")
    if not {"name", "title"} & set(fields):
        out.append("schema.properties: one of them must be 'name' or 'title': what a record is called")
    if not _words(s.get("required", [])):
        out.append("schema.required: a list of property names")
    else:
        out += [f"schema.required: '{x}' is not one of the properties" for x in s.get("required", []) if x not in fields and x != "url"]
    for k, p in fields.items():
        at = f"schema.properties.{k}"
        if not re.fullmatch(r"[A-Za-z][A-Za-z0-9_]{0,40}", str(k)):
            out.append(f"{at}: letters, digits and '_' only")
        elif k in RESERVED and k != "url":
            out.append(f"{at}: this name is taken")
        if k == "url":
            continue
        if not isinstance(p, dict):
            out.append(f"{at}: a schema such as {{type: string, description: ...}}")
            continue
        lost = [x for x, v in p.items() if v is None]
        if lost:
            out.append(f"{at}: '{lost[0]}' stands alone after a comma: put the sentence in quotes")
            continue
        out += [f"{at}.{x}: not a word of JSON Schema that is used here" for x in p if x not in WORDS and not x.startswith("x-")]
        out += [f"{at}.{x}: not known (there are {ALSO} and {NOT})" for x in p if x.startswith("x-") and x not in (ALSO, NOT)]
        if _type(p) == "object" or "properties" in p:
            out.append(f"{at}: a record is flat; give what is inside properties of their own")
        elif _type(p) not in TYPES:
            out.append(f"{at}.type: one of {', '.join(sorted(TYPES))}")
        if not isinstance(p.get("description", ""), str):
            out.append(f"{at}.description: a sentence")
        if "format" in p and p["format"] not in FORMATS:
            out.append(f"{at}.format: one of {', '.join(sorted(FORMATS))}")
        if "enum" in p and (not isinstance(p["enum"], list) or not all(isinstance(x, str) for x in p["enum"] if x is not None) or not p["enum"]):
            out.append(f"{at}.enum: a list of texts")
        out += [f"{at}.{x}: a list of names" for x in (ALSO, NOT) if not _words(p.get(x, []))]
    if not out:
        try:
            Draft202012Validator.check_schema(s)
        except SchemaError as e:
            out.append(f"schema.{'.'.join(map(str, e.absolute_path))}: {e.message}")
    return out


def check(r, base="."):
    """Every problem in a recipe; empty when it can be run."""
    if not isinstance(r, dict):
        return ["a recipe is a list of settings such as 'name:', 'sources:' and 'schema:'"]
    out = [f"{k}: not a setting (there are {', '.join(sorted(KEYS))})" for k in r if k not in KEYS | {"fields", "need"}]
    if "fields" in r or "need" in r:
        out.append("fields, need: a record is now described by 'schema:', a JSON Schema: see the README")
    if not re.fullmatch(r"[a-z][a-z0-9_-]{0,60}", str(r.get("name") or "")):
        out.append("name: needed; small letters, digits, '-' and '_', starting with a letter")
    if not isinstance(r.get("find"), str) or not r["find"].strip():
        out.append("find: needed; say in a sentence what you are looking for")
    if not _words(r.get("skip", [])):
        out.append("skip: a list of sentences")
    if not _words(r.get("sources")) or not r["sources"] or not all(re.match(r"https?://[^\s/]+", s) for s in r["sources"]):
        out.append("sources: needed; a list of web addresses starting with http:// or https://")
    try:
        s = shape(r, base)
        bad = _check_schema(s)
    except RecipeError as e:
        s, bad = None, e.problems
    out += bad
    fields = s["properties"] if isinstance(s, dict) and isinstance(s.get("properties"), dict) else {}
    v = r.get("same", [])
    out += ["same: a list of property names"] if not _words(v) else [f"same: '{x}' is not one of the properties" for x in v if fields and x not in fields]
    if r.get("until") is not None and fields:
        f = fields.get(r["until"]) if isinstance(r["until"], str) else None
        if not isinstance(f, dict) or f.get("format") not in ("date", "date-time"):
            out.append("until: the name of a property whose format is date or date-time")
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
    problems = check(r, base)
    if problems:
        raise RecipeError(problems)
    s = shape(r, base)
    fields = {k: p for k, p in s["properties"].items() if k != "url"}
    called = "name" if "name" in fields else "title"
    rules = {}
    for k, p in fields.items():
        rule = rules[k] = {"means": p.get("description") or k.replace("_", " "), "aliases": [k.replace("_", " "), *p.get(ALSO, [])], "not_keys": list(p.get(NOT, []))}
        if p.get("format") == "money":
            rule["parser"] = "money"
        if "enum" in p:
            rule["map"] = {r"\b" + re.escape(v) + r"\b": v for v in p["enum"] if v is not None}
    need = [x for x in dict.fromkeys([called, *s.get("required", [])]) if x != "url"]
    one = {**s, "type": "object", "properties": {**fields, "url": {"type": "string", "format": "uri"}}, "required": [called], "additionalProperties": False}
    spec = {
        "name": r["name"], "version": 1,
        "schema": {"json_schema": one},
        "sources": [{"url": u, "include": []} for u in dict.fromkeys(r["sources"])],
        "fields": rules,
        "deduplication": {"name_field": called, "strong_keys": [["url"]] + ([list(r["same"])] if r.get("same") else [])},
        "expiration": {"undated": "keep", **({"field": r["until"]} if r.get("until") else {})},
        "admission": {"must_have": need},
        "schedule": {"harvest_every": str(r.get("every", "24h"))},
        "crawl": {"respect_robots": r.get("robots", "follow") == "follow", "aim": r.get("new_per_run", 0), "repair": "now",
                  "give_up_after": 5, "proxy": r.get("proxy"), "no_proxy": r.get("no_proxy"), **({"default_timezone": r["timezone"]} if r.get("timezone") else {})},
    }
    learned = Lessons(base / f"{r['name']}.learned.json")
    learned.into(rules)
    judged = learned.judged(called)
    skip = [*r.get("skip", []), *(e["text"] for e in judged if not e["wanted"])]
    if skip:          # what was judged stands on both sides beside the descriptions: a record goes with what it is most like
        like = {"wanted": r["find"], **{f"like {i}": e["text"] for i, e in enumerate(judged) if e["wanted"]}}
        spec["kinds"] = {"field": None, "types": {"wanted": like, "not_wanted": skip}, "examples": judged}
    try:
        p = build_profile(spec, base, path=base / f"{r['name']}.yaml")
        p.lessons = learned
        if learned.records:
            p.settle = lambda fields: learned.settle(p, fields)
        return p
    except ProfileError as e:
        raise RecipeError([p.split(": ", 1)[-1] for p in e.problems]) from e
