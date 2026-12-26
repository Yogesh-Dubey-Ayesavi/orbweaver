"""Does a record belong to the kinds of thing a profile asks for? Told by meaning, not by words.

A profile names two files under `kinds`:
  types     what is wanted, by name, and what is not: a sentence each, in plain English
  examples  records a person has judged: {"text", "wanted"} a line
and `field`, the property that carries the answer.

A small sentence model (bge-small-en-v1.5, 67 MB, on the CPU, offline) turns a text into a point such that texts that
mean the same lie close together. A record belongs when it lies closer to something wanted than to anything not
wanted, and that together with the side of the examples it lies on speaks for it. The descriptions weigh enough to
carry a kind that has no example yet; the examples settle what the descriptions leave close.
Its kind is the wanted description it lies closest to. From a name alone only a clear 'no' is taken: enough to spare
the download of most pages that would be thrown away.
"""
import hashlib
import json
import re
import threading
from pathlib import Path

import numpy as np
import yaml

from .. import ROOT
from . import normalize as N
from . import proxy as ways

MODEL = ROOT / "models" / "bge-small-en-v1.5"
SOURCE = "https://huggingface.co/Xenova/bge-small-en-v1.5/resolve/ea104dacec62c0de699686887e3f920caeb4f3e3/"
FILES = {"model.onnx": ("onnx/model_fp16.onnx", "4d76223b73a3fd708f009a93a830a6ed5e536b07c77d3c812ba7b35a4988d767"),
         "tokenizer.json": ("tokenizer.json", "d241a60d5e8f04cc1b2b3e9ef7a4921b27bf526d9f6050ab90f9267a1f9e5c66")}
TOKENS, ABOUT = 160, 500
WEIGHT, EVEN = 30, .05       # how much the descriptions count beside the examples; being this much closer says nothing yet
CLEAR_NO = -3.0              # from the name alone; measured on the examples: spares 4 of 5 unwanted pages
MARK = hashlib.sha256(json.dumps([FILES["model.onnx"][1], TOKENS, ABOUT]).encode()).hexdigest()[:12]
NOT = "not one of the kinds asked for"


class Reader:
    """The sentence model. One for the whole program, loaded when first needed."""
    _one, _lock = None, threading.Lock()

    def __init__(self, way):
        try:
            import onnxruntime as ort
            from tokenizers import Tokenizer
        except ImportError as e:
            raise RuntimeError("this profile sorts by meaning: it needs onnxruntime and tokenizers (Python 3.12 to 3.14)") from e
        self._fetch(way)
        self.tok = Tokenizer.from_file(str(MODEL / "tokenizer.json"))
        self.tok.enable_truncation(TOKENS)
        self.tok.enable_padding()
        so = ort.SessionOptions()
        so.intra_op_num_threads = 2
        self.net = ort.InferenceSession(str(MODEL / "model.onnx"), so, providers=["CPUExecutionProvider"])

    @staticmethod
    def _fetch(way):
        """The model's files, once; checked, so that a cut-off download is never used."""
        for name, (path, sha) in FILES.items():
            at = MODEL / name
            if at.is_file():
                continue
            with way.session() as s:
                r = s.get(SOURCE + path, timeout=300)
            r.raise_for_status()
            if hashlib.sha256(r.content).hexdigest() != sha:
                raise RuntimeError(f"{name}: the download is not the file expected")
            MODEL.mkdir(parents=True, exist_ok=True)
            part = at.with_suffix(".part")
            part.write_bytes(r.content)
            part.rename(at)

    @classmethod
    def get(cls, profile):
        """`profile` says which way to download it, the first time."""
        with cls._lock:
            cls._one = cls._one or cls(ways.of(profile))
            return cls._one

    def points(self, texts, batch=16):
        out, order = [None] * len(texts), sorted(range(len(texts)), key=lambda i: len(texts[i]))
        for k in range(0, len(texts), batch):
            at = order[k:k + batch]
            enc = self.tok.encode_batch([texts[i] for i in at])
            ids = np.array([e.ids for e in enc], dtype=np.int64)
            got = self.net.run(None, {"input_ids": ids, "attention_mask": np.array([e.attention_mask for e in enc], dtype=np.int64),
                                      "token_type_ids": np.zeros_like(ids)})[0][:, 0].astype(np.float64)
            for i, v in zip(at, got / np.linalg.norm(got, axis=1, keepdims=True)):
                out[i] = v
        return np.array(out)


def learn_side(points, wanted, steps=1200):
    """The plane that parts wanted from unwanted examples (logistic regression; the rarer side counts for more)."""
    mid = points.mean(0)
    x, w = np.c_[(points - mid) * 20, np.ones(len(points))], np.zeros(points.shape[1] + 1)
    weight = np.where(wanted, (~wanted).sum() / max(1, wanted.sum()), 1.0)
    for _ in range(steps):
        p = 1 / (1 + np.exp(-x @ w))
        w -= .3 * (x.T @ ((p - wanted) * weight) / weight.sum() + .01 * np.r_[w[:-1], 0])
    return mid, w


def text_of(fields, name_field="name"):
    about = re.sub(r"<[^>]+>", " ", N.label(fields.get("description")))[:ABOUT]
    return f"{N.label(fields.get(name_field))}. {about}".strip()


class Kinds:
    def __init__(self, field, types, examples, profile):
        self.field, self.types, self.examples, self.p = field, types, examples, profile
        self.names = list(types["wanted"])
        self._told = {e["text"]: e["wanted"] for e in examples}
        self._ready, self._lock = None, threading.Lock()
        self._points, self._new = {}, {}

    @staticmethod
    def key(text):
        return hashlib.sha256(f"{MARK}|{text}".encode()).hexdigest()[:32]

    def points(self, texts):
        """Where each text lies; read by the model once, however often it comes up, in this run or an earlier one."""
        keys = [self.key(t) for t in texts]
        todo = {k: t for k, t in zip(keys, texts) if k not in self._points}
        if todo:
            got = dict(zip(todo, Reader.get(self.p).points(list(todo.values())).astype(np.float32)))
            self._points.update(got)
            self._new.update(got)
        return np.array([self._points[k] for k in keys], dtype=np.float64)

    def _model(self):
        with self._lock:
            if self._ready is None:
                before, kept = [], MODEL / f"examples-{MARK}.npz"          # reading all examples takes most of a minute: only new ones are read
                if kept.is_file():
                    with np.load(kept) as old:
                        before = old["keys"].tolist()                 # other recipes' examples are in it too: they stay
                        for k, p in zip(before, old["points"]):
                            self._points.setdefault(k, p)
                full = [e["text"] for e in self.examples]
                texts, y = full + [t.split(". ")[0] for t in full], np.array([e["wanted"] for e in self.examples] * 2, dtype=bool)
                lines = [*self.types["wanted"].values(), *self.types["not_wanted"]]      # names alone are examples too: a list often gives nothing else
                fresh = any(self.key(t) not in self._points for t in lines + texts)
                near, x = self.points(lines), self.points(texts) if texts else None
                if fresh:
                    MODEL.mkdir(parents=True, exist_ok=True)
                    keys = list(dict.fromkeys([*before, *map(self.key, lines + texts)]))
                    part = kept.with_name(f"{kept.stem}-{threading.get_ident()}.part.npz")
                    np.savez(part, keys=np.array(keys), points=np.array([self._points[k] for k in keys]))
                    part.replace(kept)
                n = len(self.names)
                self._ready = near[:n], near[n:], learn_side(x, y) if y.any() and not y.all() else (None, None)
            return self._ready

    def weigh(self, texts):
        """[(nearest wanted kind, how much closer it is than the nearest unwanted one, what all of it says: above 0 for yes)]"""
        want, dont, (mid, w) = self._model()
        p = self.points(texts)
        near = p @ want.T
        if w is None:                    # nobody has judged anything yet: the descriptions alone decide
            return [(self.names[int(a.argmax())], float(a.max() - b.max()), float(WEIGHT * (a.max() - b.max()))) for a, b in zip(near, p @ dont.T)]
        side = np.c_[(p - mid) * 20, np.ones(len(p))] @ w
        return [(self.names[int(a.argmax())], float(a.max() - b.max()), float(s + WEIGHT * (a.max() - b.max() - EVEN))) for a, b, s in zip(near, p @ dont.T, side)]

    def tell(self, fields, name_field="name"):
        """(the kind, None) or (None, why not)."""
        text = text_of(fields, name_field)
        kind, closer, says = self.weigh([text])[0]
        told = self._told.get(text)                   # a person has judged this very one
        return (kind, None) if (told if told is not None else closer > 0 and says > 0) else (None, NOT)

    def clear_no(self, names):
        """For each name: is it plain from the name alone that this is not asked for?"""
        return [says < CLEAR_NO for _, _, says in self.weigh([f"{n}." for n in names])] if names else []

    def load(self, conn):
        for r in conn.execute("SELECT text_key, point FROM kind_points"):
            self._points.setdefault(r["text_key"], np.frombuffer(r["point"], dtype=np.float16).astype(np.float32))

    def save(self, conn):
        new, self._new = self._new, {}
        if new:
            with conn.cursor() as cur:
                cur.executemany("INSERT INTO kind_points(text_key, point) VALUES (%s,%s) ON CONFLICT DO NOTHING",
                                [(k, v.astype(np.float16).tobytes()) for k, v in new.items()])


def teach(profile, judged):
    """Add what a person said of some records: [(fields, wanted)]. The latest word on a record counts.
    Returns how many were added or changed. The next run, and the next `audit`, judge by it."""
    path = profile.path.parent / profile.spec["kinds"]["examples"]
    held = {e["text"]: e for e in _examples(path)}
    n = 0
    for fields, wanted in judged:
        t = text_of(fields, profile.name_field)
        n += t not in held or held[t]["wanted"] != wanted
        held[t] = {"text": t, "wanted": bool(wanted)}
    part = path.with_suffix(".part")
    part.write_text("".join(json.dumps(e, ensure_ascii=False) + "\n" for e in held.values()), encoding="utf-8")
    part.replace(path)
    profile.__dict__.pop("_kinds", None)
    return n


UP, DOWN = {"up", "yes", "y", "1", "+", "👍", "keep"}, {"down", "no", "n", "0", "-", "👎", "drop"}


def votes(path):
    """{link: wanted} from a sheet with an 'Event link' (or 'url') and a 'Vote' column."""
    import csv
    out = {}
    with open(path, newline="", encoding="utf-8-sig") as f:
        for row in csv.DictReader(f):
            v, link = (row.get("Vote") or "").strip().lower().lstrip("'"), row.get("Event link") or row.get("url")
            if link and v in UP | DOWN:
                out[link] = v in UP
    return out


def of(profile):
    """The profile's Kinds, or None when it asks for none."""
    if not hasattr(profile, "_kinds"):
        spec = profile.spec.get("kinds")
        if spec:
            types, examples = _files(spec, profile.path.parent)
            profile._kinds = Kinds(spec["field"], types, examples, profile)
        else:
            profile._kinds = None
    return profile._kinds


def _examples(path):
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()] if path.is_file() else []


def _files(spec, base):
    """`types` is a file or the descriptions themselves; the examples start empty where a profile brings none."""
    types = spec["types"] if isinstance(spec["types"], dict) else yaml.safe_load((base / spec["types"]).read_text(encoding="utf-8"))
    return types, spec["examples"] if isinstance(spec["examples"], list) else _examples(base / spec["examples"])


def problems(spec, props, base):
    """What is wrong with a profile's `kinds`."""
    if not isinstance(spec, dict) or set(spec) != {"field", "types", "examples"}:
        return ["kinds: needs field, types and examples, and nothing else"]
    inline = isinstance(spec["types"], dict)
    if spec["field"] not in props and not (inline and spec["field"] is None):
        return [f"kinds.field: '{spec['field']}' is not a property of the schema"]
    try:
        types, examples = _files(spec, Path(base))
    except (OSError, ValueError, yaml.YAMLError) as e:
        return [f"kinds: {str(e).splitlines()[0]}"]
    said = lambda x: isinstance(x, str) and x.strip()      # noqa: E731
    if not isinstance(types, dict) or not isinstance(types.get("wanted"), dict) or not types["wanted"] or not all(map(said, types["wanted"].values())) \
            or not isinstance(types.get("not_wanted"), list) or not types["not_wanted"] or not all(map(said, types["not_wanted"])):
        return [f"kinds.types: {spec['types']} needs wanted (name: sentence) and not_wanted (a list of sentences)"]
    if not inline and len({bool(e.get("wanted")) for e in examples}) < 2:
        return [f"kinds.examples: {spec['examples']} needs examples of both, wanted and not"]
    return []
