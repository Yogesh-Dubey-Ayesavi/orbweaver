"""Load, resolve and validate a discovery profile before any network request.

A profile answers four questions (what to collect, where to look, how to extract, when two
records are the same) and is plain data. Errors are reported as "<profile>: <path>: <problem>".
"""
import hashlib
import json
import re
from pathlib import Path

import yaml
from jsonschema import Draft202012Validator

from . import proxy as proxies
from .normalize import PARSERS

VOCAB_PATH = Path(__file__).parent / "vocab" / "schemaorg.json"
DATATYPES = {"Text", "URL", "Number", "Integer", "Boolean", "Date", "DateTime"}
SOURCE_TYPES = {"auto", "page", "feed", "sitemap"}
RULE_KEYS = {"aliases", "keys", "not_keys", "must_say", "selectors", "xpath", "regex", "attribute", "parser", "map", "from", "override", "template", "plural", "say", "later", "means", "columns", "not_columns", "labels"}
SOURCE_KEYS = {"url", "priority", "type", "fields", "item_selector", "include", "exclude"}
_DURATION = re.compile(r"^(\d+)\s*(m|h|d)$")

DEFAULTS = {
    "sources": [], "inputs": [], "fields": {},
    "discovery": {"include": [], "exclude": [], "hints": [], "doubts": [], "max_pages_per_run": 100, "max_depth": 2,
                  "allow_domains": [], "item_selector": None},
    "deduplication": {"each_time": False, "strong_keys": [], "compare": [], "conflicts": [], "thresholds": {"merge": 0.88, "review": 0.70},
                      "min_fields": 2, "date_window_days": 3, "date_veto_days": 30, "veto_fields": None,
                      "name_field": None},
    "schedule": {"discover_every": "24h", "refresh_every": "24h", "harvest_every": "24h"},
    # how learned sites are judged over time; see score.py
    "site_scoring": {"retire": True, "weights": {"yield": 0.4, "fresh": 0.35, "complete": 0.15, "reliable": 0.1},
                     "good_yield": 30, "good_fresh": 10, "retire_below": 25, "stale_after": "60d", "min_harvests": 6,
                     "min_age": "21d", "window": "90d", "recheck_after": "45d", "keep": []},
    "expiration": {},
    "admission": {"strict": False, "must_have": [], "one_of": [], "important": [], "min_important": 0, "block": [], "max_ahead": None},      # what may be listed; see admit.py
    "crawl": {"min_delay": 0.0, "timeout": 17, "retries": 2, "workers": 4, "reuse_seconds": 300, "at_once": {}, "aim": 0, "reread_after": "7d",
              "give_up_after": 0, "site_minutes": 0, "repair": "now",
              "respect_robots": False, "default_timezone": None, "proxy": None, "no_proxy": None},
}


class ProfileError(Exception):
    def __init__(self, name, problems):
        self.problems = [f"{name}: {p}" for p in problems]
        super().__init__("\n".join(self.problems))


def parse_duration(text) -> int:
    m = _DURATION.match(str(text).strip())
    if not m:
        raise ValueError(f"'{text}' is not a duration like 30m, 6h or 1d")
    return int(m.group(1)) * {"m": 60, "h": 3600, "d": 86400}[m.group(2)]


class Prop:
    def __init__(self, name, kind, accepts=(), enum=None, origin="schema.org", many=False, stated=False):
        self.name, self.kind, self.accepts, self.enum, self.origin = name, kind, list(accepts), enum, origin
        self.many = many            # several of them, kept as a list
        self.stated = stated        # taken only from schema.org markup that names it, never guessed from a page's words

    def json_schema(self):
        k = self.kind
        base = {"text": {"type": "string"}, "url": {"type": "string"},
                "date": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}$"},
                "datetime": {"type": "string", "pattern": r"^\d{4}-\d{2}-\d{2}(T.+)?$"},
                "number": {"type": "number"}, "integer": {"type": "integer"}, "boolean": {"type": "boolean"},
                "object": {"type": "array", "items": {"type": ["string", "object"]}} if self.many else {"type": ["string", "object"]}, "list": {"type": "array", "items": {"type": "string"}}}[k]
        return {**base, "enum": self.enum} if self.enum else base


class Vocabulary:
    def __init__(self, data):
        self.data, self.types = data, data["types"]
        self.version = data["mapping_version"]

    def properties(self, type_name):
        """Own and inherited properties of a type, nearest definition winning."""
        props, t = {}, type_name
        while t:
            for k, v in self.types[t]["properties"].items():
                props.setdefault(k, v)
            t = self.types[t]["parent"]
        return props

    def type_family(self, type_name):
        """The type and every subtype of it: a page that says EducationEvent is an Event."""
        return {t for t in self.types if self._is_a(t, type_name)}

    def _is_a(self, t, ancestor):
        while t:
            if t == ancestor:
                return True
            t = self.types[t]["parent"]
        return False


def kind_from_accepts(accepts):
    a = set(accepts)
    if a - DATATYPES:
        return "object"
    for dt, kind in (("Boolean", "boolean"), ("Integer", "integer"), ("Number", "number"),
                     ("DateTime", "datetime"), ("Date", "date")):
        if dt in a:
            return kind
    return "url" if a == {"URL"} else "text"


def kind_from_json_schema(spec):
    if "$ref" in spec or "properties" in spec:
        return "object"
    t, f = spec.get("type"), spec.get("format")
    t = next((x for x in t if x != "null"), None) if isinstance(t, list) else t
    if t == "string":
        return {"date": "date", "date-time": "datetime", "uri": "url", "url": "url"}.get(f, "text")
    return {"number": "number", "integer": "integer", "boolean": "boolean",
            "array": "list", "object": "object"}.get(t, "text")


class Schema:
    def __init__(self, props, required, json_schema, type_names, source, version):
        self.props, self.required, self.json_schema = props, required, json_schema
        self.type_names, self.source, self.version = type_names, source, version
        self.validator = Draft202012Validator(json_schema)
        self.hash = hashlib.sha256(json.dumps([json_schema, source, version], sort_keys=True).encode()).hexdigest()[:16]

    def validate(self, fields):
        errors = [f"{'.'.join(map(str, e.absolute_path)) or '$'}: {e.message}" for e in self.validator.iter_errors(fields)]
        return sorted(set(errors))


def _schema_json(props, required, extra=None):
    return {"$schema": "https://json-schema.org/draft/2020-12/schema", "type": "object",
            "properties": {k: p.json_schema() for k, p in props.items()}, "required": sorted(required),
            "additionalProperties": False, **(extra or {})}


class Profile:
    settle = None          # settle(fields) puts right what was learned from corrections, in place, and returns the properties it changed

    def __init__(self, name, spec, schema, path=None):
        self.name, self.spec, self.schema, self.path = name, spec, schema, path
        self.version = spec["version"]
        self.sources = spec["sources"]
        self.inputs = spec["inputs"]
        self.discovery, self.dedup = spec["discovery"], spec["deduplication"]
        self.proxy, self.no_proxy = (spec["crawl"].pop(k, None) for k in ("proxy", "no_proxy"))      # out of the spec: that is stored, and a proxy may hold a password
        self.crawl, self.schedule, self.expiration = spec["crawl"], spec["schedule"], spec["expiration"]
        self.site_scoring, self.admission = spec["site_scoring"], spec["admission"]
        self.rules = spec["fields"]
        self.rules_hash = hashlib.sha256(json.dumps(
            [spec["fields"], spec["discovery"], [s.get("fields") for s in spec["sources"]]],
            sort_keys=True).encode()).hexdigest()[:16]
        self.spec_hash = hashlib.sha256(json.dumps(spec, sort_keys=True, default=str).encode()).hexdigest()[:16]
        self.undated = self.expiration.get("undated") == "keep"      # places, offers: true until said otherwise, not because of a day still to come
        self.name_field = self.dedup["name_field"] or ("name" if "name" in schema.props else "title")

    def rule_for(self, prop, source=None):
        """The field rule for `prop`, with a source-level override replacing the profile's rule."""
        if source and prop in (source.get("fields") or {}):
            return source["fields"][prop]
        return self.rules.get(prop)

    def source_for(self, lead_url):
        return next((s for s in self.sources if lead_url and s["url"] == lead_url), None)


def _check_rule(rule, props, path, problems, own_prop=None):
    if not isinstance(rule, dict):
        problems.append(f"{path}: a field rule must be a mapping")
        return
    for k in rule:
        if k not in RULE_KEYS:
            problems.append(f"{path}.{k}: unknown key (allowed: {', '.join(sorted(RULE_KEYS))})")
    if rule.get("parser") and rule["parser"] not in PARSERS:
        problems.append(f"{path}.parser: unknown parser '{rule['parser']}' (known: {', '.join(sorted(PARSERS))})")
    for f in _as_list(rule.get("from")):
        if f not in props or f == own_prop:
            problems.append(f"{path}.from: '{f}' is not another property of the schema")
    for key in ("aliases", "keys", "not_keys", "must_say", "selectors"):
        v = rule.get(key, [])
        if not isinstance(v, list) or not all(isinstance(x, str) and x for x in v):
            problems.append(f"{path}.{key}: must be a list of strings")
    if not isinstance(rule.get("means", ""), str):
        problems.append(f"{path}.means: must be a sentence")
    later = rule.get("later")
    if later is not None and not (isinstance(later, dict) and later.get("status") in props and set(later) <= {"status", "words", "not_words", "opens"}
                                  and isinstance(later.get("words"), list) and later["words"] and all(isinstance(w, str) for w in [*later["words"], *later.get("not_words", [])])):
        problems.append(f"{path}.later: needs a status (a property of the schema) and words, a list; may have not_words and opens")
    say = rule.get("say")
    if say is not None:
        if not isinstance(say, dict) or say.get("as") not in ("count", "amount", "doer", "prose"):
            problems.append(f"{path}.say: must be a mapping with 'as: count, amount, doer or prose'")
        else:
            for key in ("words", "whole", "not_words"):
                if not isinstance(say.get(key, []), list) or not all(isinstance(x, str) and x for x in say.get(key, [])):
                    problems.append(f"{path}.say.{key}: must be a list of strings")
            if say["as"] != "prose" and not say.get("words"):
                problems.append(f"{path}.say.words: needed for 'as: {say['as']}'")
    for sel in rule.get("selectors") or []:
        try:
            from cssselect import GenericTranslator
            GenericTranslator().css_to_xpath(sel)
        except Exception as e:  # noqa: BLE001
            problems.append(f"{path}.selectors: '{sel}' is not a valid CSS selector ({e})")
    from lxml import etree
    for xp in _as_list(rule.get("xpath")):
        try:
            etree.XPath(xp)
        except etree.XPathSyntaxError as e:
            problems.append(f"{path}.xpath: '{xp}' is not valid XPath ({e})")
    for rx in _as_list(rule.get("regex")) + list((rule.get("map") or {}).keys()):
        try:
            re.compile(rx)
        except re.error as e:
            problems.append(f"{path}.regex/map: '{rx}' is not a valid pattern ({e})")
    for rx in _as_list(rule.get("regex")):
        if len(rx) > 300:
            problems.append(f"{path}.regex: pattern is longer than 300 characters")


def _as_list(v):
    return [] if v is None else v if isinstance(v, list) else [v]


def _merge(base, over):
    out = json.loads(json.dumps(base))
    for k, v in (over or {}).items():
        out[k] = _merge(out[k], v) if isinstance(v, dict) and isinstance(out.get(k), dict) else v
    return out


def _resolve_schema(name, spec, base_dir, problems):
    s = spec.get("schema") or {}
    vocab_url, json_path = s.get("vocabulary"), s.get("json_schema")
    if bool(vocab_url) == bool(json_path):
        problems.append("schema: give exactly one of 'vocabulary' (a schema.org type) or 'json_schema' (a file, or the schema itself)")
        return None
    extensions = s.get("extensions") or {}
    props, extra_required, type_names = {}, [], set()
    if vocab_url:
        vocab = Vocabulary(json.loads(VOCAB_PATH.read_text()))
        type_name = vocab_url.rstrip("/").rsplit("/", 1)[-1]
        if not vocab_url.startswith(vocab.data["vocabulary"]) or type_name not in vocab.types:
            problems.append(f"schema.vocabulary: '{vocab_url}' is not a type in the bundled schema.org mapping "
                            f"(known: {', '.join(sorted(t for t in vocab.types if vocab._is_a(t, 'Thing')))})")
            return None
        all_props = vocab.properties(type_name)
        select, stated, many = s.get("select"), s.get("stated") or [], vocab.data.get("many", [])
        for sel in [*(select or []), *stated]:
            if sel not in all_props:
                problems.append(f"schema.select: '{sel}' is not a property of {type_name}")
        for k, accepts in all_props.items():
            if select is None or k in select or k in stated:
                kind = kind_from_accepts(accepts)
                props[k] = Prop(k, "list" if k in many and kind == "text" else kind, accepts, many=k in many, stated=k in stated)
        type_names, source, version = vocab.type_family(type_name), f"{vocab_url}", vocab.version
        base_schema = {}
    else:
        inline = isinstance(json_path, dict)
        path = None if inline else base_dir / json_path
        try:
            doc = json_path if inline else json.loads(path.read_text())
            Draft202012Validator.check_schema(doc)
        except FileNotFoundError:
            problems.append(f"schema.json_schema: file '{json_path}' not found")
            return None
        except Exception as e:  # noqa: BLE001
            problems.append(f"schema.json_schema: '{json_path}' is not a valid JSON Schema ({str(e).splitlines()[0]})")
            return None
        for k, p in (doc.get("properties") or {}).items():
            props[k] = Prop(k, kind_from_json_schema(p), enum=p.get("enum"), origin="json-schema")
        extra_required = list(doc.get("required") or [])
        raw = json.dumps(doc, sort_keys=True).encode() if inline else path.read_bytes()
        source, version, base_schema = "inline" if inline else f"file:{json_path}", hashlib.sha256(raw).hexdigest()[:12], doc
    for k, spec_ in extensions.items():
        if k in props:
            problems.append(f"schema.extensions.{k}: collides with an existing property")
            continue
        try:
            Draft202012Validator.check_schema(spec_)
        except Exception as e:  # noqa: BLE001
            problems.append(f"schema.extensions.{k}: not a valid JSON Schema fragment ({str(e).splitlines()[0]})")
            continue
        kind = kind_from_json_schema(spec_)
        props[k] = Prop(k, kind, enum=spec_.get("enum"), origin="extension")
    required = list(dict.fromkeys(list(s.get("required") or []) + extra_required))
    for r in required:
        if r not in props:
            problems.append(f"schema.required: '{r}' is not a property of the schema")
    required = [r for r in required if r in props]
    if base_schema:     # a user-supplied JSON Schema is applied as written, plus profile extensions and required
        js = json.loads(json.dumps(base_schema))
        js.setdefault("type", "object")
        js.setdefault("properties", {}).update(extensions)
        js["required"] = sorted(set(js.get("required", [])) | set(required))
    else:
        js = _schema_json(props, required)
    return Schema(props, required, js, type_names, source, version)


def build_profile(spec, base_dir=Path("."), name=None, path=None):
    name = (spec or {}).get("name") or name or "profile"
    problems = []
    if not isinstance(spec, dict):
        raise ProfileError(name, ["$: a profile must be a YAML mapping"])
    for k in spec:
        if k not in {"name", "version", "schema", "sources", "inputs", "discovery", "fields", "deduplication",
                     "schedule", "expiration", "crawl", "site_scoring", "admission", "kinds"}:
            problems.append(f"{k}: unknown top-level key")
    if not re.fullmatch(r"[a-z][a-z0-9_-]*", str(spec.get("name", ""))):
        problems.append("name: required, lowercase letters, digits, '-' or '_'")
    if not isinstance(spec.get("version"), int) or spec["version"] < 1:
        problems.append("version: required, a whole number of 1 or more")
    spec = _merge(DEFAULTS, spec)
    schema = _resolve_schema(name, spec, base_dir, problems)
    if schema is None:
        raise ProfileError(name, problems)
    props = schema.props

    for i, src in enumerate(spec["sources"]):
        p = f"sources[{i}]"
        if not re.match(r"https?://", str(src.get("url", ""))):
            problems.append(f"{p}.url: must be an http(s) URL")
        if not isinstance(src.get("priority", 5), int):
            problems.append(f"{p}.priority: must be a whole number (1 is most authoritative)")
        if src.get("type", "auto") not in SOURCE_TYPES:
            problems.append(f"{p}.type: must be one of {sorted(SOURCE_TYPES)}")
        src.setdefault("priority", 5)
        for k in src:
            if k not in SOURCE_KEYS:
                problems.append(f"{p}.{k}: unknown key (allowed: {', '.join(sorted(SOURCE_KEYS))})")
        for k in ("include", "exclude"):
            if k in src and not (isinstance(src[k], list) and all(isinstance(x, str) for x in src[k])):
                problems.append(f"{p}.{k}: must be a list of strings")
        for sel in [src.get("item_selector")] if src.get("item_selector") else []:
            try:
                from cssselect import GenericTranslator
                GenericTranslator().css_to_xpath(sel)
            except Exception as e:  # noqa: BLE001
                problems.append(f"{p}.item_selector: '{sel}' is not a valid CSS selector ({e})")
        for prop, rule in (src.get("fields") or {}).items():
            if prop not in props:
                problems.append(f"{p}.fields.{prop}: not a property of the schema")
            else:
                _check_rule(rule, props, f"{p}.fields.{prop}", problems, prop)
    for prop, rule in spec["fields"].items():
        if prop not in props:
            problems.append(f"fields.{prop}: not a property of the schema")
        else:
            _check_rule(rule, props, f"fields.{prop}", problems, prop)
    if spec.get("kinds"):
        from . import kinds
        problems += kinds.problems(spec["kinds"], props, base_dir)
    d = spec["discovery"]
    for key in ("include", "exclude", "hints", "doubts", "allow_domains"):
        if not isinstance(d[key], list) or not all(isinstance(x, str) for x in d[key]):
            problems.append(f"discovery.{key}: must be a list of strings")
    for key in ("max_pages_per_run", "max_depth"):
        if not isinstance(d[key], int) or d[key] < 0 or (key == "max_pages_per_run" and d[key] < 1):
            problems.append(f"discovery.{key}: must be a positive whole number")
    dd = spec["deduplication"]
    for i, group in enumerate(dd["strong_keys"]):
        if not isinstance(group, list) or not group or any(f not in props for f in group):
            problems.append(f"deduplication.strong_keys[{i}]: must be a list of schema properties")
    cmp_ = dd["compare"]
    for f in (cmp_.keys() if isinstance(cmp_, dict) else cmp_):
        if f not in props:
            problems.append(f"deduplication.compare: '{f}' is not a property of the schema")
    if isinstance(cmp_, dict):
        for f, v in cmp_.items():
            w, floor = (v.get("weight", 1), v.get("min")) if isinstance(v, dict) else (v, None)
            if not isinstance(w, (int, float)) or isinstance(w, bool) or w <= 0:
                problems.append(f"deduplication.compare.{f}: weight must be a positive number")
            if floor is not None and not (isinstance(floor, (int, float)) and 0 < floor <= 1):
                problems.append(f"deduplication.compare.{f}.min: must be a number above 0 and at most 1")
    for key in ("conflicts", "veto_fields"):
        for f in dd[key] or []:
            if f not in props:
                problems.append(f"deduplication.{key}: '{f}' is not a property of the schema")
    t = dd["thresholds"]
    if not (0 < t["review"] <= t["merge"] <= 1):
        problems.append("deduplication.thresholds: need 0 < review <= merge <= 1")
    if dd["name_field"] and dd["name_field"] not in props:
        problems.append(f"deduplication.name_field: '{dd['name_field']}' is not a property of the schema")
    for key, value in spec["schedule"].items():
        try:
            parse_duration(value)
        except ValueError as e:
            problems.append(f"schedule.{key}: {e}")
    ad = spec["admission"]
    for key in set(ad) - set(DEFAULTS["admission"]):
        problems.append(f"admission.{key}: unknown key (allowed: {', '.join(sorted(DEFAULTS['admission']))})")
    if not isinstance(ad["strict"], bool):
        problems.append("admission.strict: must be true or false")
    if not isinstance(ad["block"], list) or not all(isinstance(x, str) and x for x in ad["block"]):
        problems.append("admission.block: must be a list of words")
    if not isinstance(ad["min_important"], int) or not 0 <= ad["min_important"] <= len(ad["important"] or []):
        problems.append("admission.min_important: a whole number, at most as many as there are important fields")
    if not isinstance(ad["must_have"], list) or not isinstance(ad["important"], list) or not isinstance(ad["one_of"], list) or not all(isinstance(g, list) and g for g in ad["one_of"]):
        problems.append("admission: must_have is a list of fields, one_of a list of lists of fields")
    else:
        for f in [*ad["must_have"], *ad["important"], *(f for g in ad["one_of"] for f in g)]:
            if f not in props:
                problems.append(f"admission: '{f}' is not a property of the schema")
    ss = spec["site_scoring"]
    for key in set(ss) - set(DEFAULTS["site_scoring"]):
        problems.append(f"site_scoring.{key}: unknown key (allowed: {', '.join(sorted(DEFAULTS['site_scoring']))})")
    for key in ("stale_after", "min_age", "window", "recheck_after"):
        try:
            parse_duration(ss[key])
        except ValueError as e:
            problems.append(f"site_scoring.{key}: {e}")
    num = lambda v: isinstance(v, (int, float)) and not isinstance(v, bool) and v >= 0      # noqa: E731
    for key in ("good_yield", "good_fresh"):
        if not num(ss[key]) or not ss[key]:
            problems.append(f"site_scoring.{key}: must be a number above 0")
    if not num(ss["retire_below"]) or ss["retire_below"] > 100:
        problems.append("site_scoring.retire_below: must be a number from 0 to 100")
    if not isinstance(ss["min_harvests"], int) or ss["min_harvests"] < 1:
        problems.append("site_scoring.min_harvests: must be a whole number of 1 or more")
    w = ss["weights"]
    if not isinstance(w, dict) or set(w) - {"yield", "fresh", "complete", "reliable"} or not all(map(num, w.values())) or not sum(w.values()):
        problems.append("site_scoring.weights: numbers for yield, fresh, complete and reliable, not all 0")
    if not isinstance(ss["retire"], bool):
        problems.append("site_scoring.retire: must be true or false")
    if not isinstance(ss["keep"], list) or not all(isinstance(x, str) and x for x in ss["keep"]):
        problems.append("site_scoring.keep: must be a list of addresses, or parts of them")
    exp = spec["expiration"]
    if exp.get("undated") not in (None, "keep"):
        problems.append("expiration.undated: 'keep' to list records that state no date, or leave it out")
    if exp and not (exp.get("undated") and "field" not in exp):
        if exp.get("field") not in props:
            problems.append(f"expiration.field: '{exp.get('field')}' is not a property of the schema")
        elif props[exp["field"]].kind not in ("date", "datetime"):
            problems.append(f"expiration.field: '{exp['field']}' is not a date property")
    if not isinstance(spec["crawl"]["aim"], int) or isinstance(spec["crawl"]["aim"], bool) or spec["crawl"]["aim"] < 0:
        problems.append("crawl.aim: how many new records a run should bring, a whole number; 0 for all there are")
    if not re.fullmatch(r"\d+[mhdw]", str(spec["crawl"]["reread_after"])):
        problems.append("crawl.reread_after: a time such as 12h or 7d")
    if not all(isinstance(n, int) and 1 <= n <= 5 for n in spec["crawl"]["at_once"].values()):
        problems.append("crawl.at_once: each host needs a whole number from 1 to 5")
    if spec["crawl"]["repair"] not in ("now", "later"):
        problems.append("crawl.repair: must be now or later")
    for key in ("give_up_after", "site_minutes"):
        if not num(spec["crawl"][key]):
            problems.append(f"crawl.{key}: a number, 0 for no limit")
    for key, sound in (("proxy", proxies.sound), ("no_proxy", proxies.hosts)):
        try:
            sound(spec["crawl"][key])
        except proxies.ProxyError as e:
            problems.append(f"crawl.{key}: {str(e).split(': ', 1)[-1]}")
    tz = spec["crawl"].get("default_timezone")
    if tz:
        try:
            from zoneinfo import ZoneInfo
            ZoneInfo(tz)
        except Exception:  # noqa: BLE001
            problems.append(f"crawl.default_timezone: '{tz}' is not a known time zone")
    if problems:
        raise ProfileError(name, problems)
    return Profile(name, spec, schema, path)


def _read(path, seen=()):
    """The file's settings laid over those of the profile it `extends`: mappings are merged, anything else replaced."""
    if path.resolve() in seen:
        raise ProfileError(path.name, ["extends: goes round in a circle"])
    spec = yaml.safe_load(path.read_text(encoding="utf-8"))
    base = spec.pop("extends", None) if isinstance(spec, dict) else None
    if not base:
        return spec
    if not (path.parent / base).is_file():
        raise ProfileError(path.name, [f"extends: '{base}' not found beside it"])

    def over(a, b):
        return {**a, **{k: over(a[k], v) if isinstance(v, dict) and isinstance(a.get(k), dict) else v for k, v in b.items()}}
    return over(_read(path.parent / base, (*seen, path.resolve())), spec)


def load_profile(path, override=None) -> Profile:
    """Read a YAML profile. `override` (a dict) is merged over the file, for tests and one-off runs."""
    path = Path(path)
    spec = _read(path)
    if override:
        spec = {**spec, **override}
    return build_profile(spec, path.parent, name=path.stem, path=path)
