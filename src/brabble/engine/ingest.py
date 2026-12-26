"""Observations, entity resolution, canonical records, review decisions, expiration.

Every candidate is saved as a source observation linked to one entity. The entity's canonical
record is always rebuilt from its observations, so a wrong merge is undone by moving an
observation back (`split_observation`) and nothing is lost.
"""
from datetime import datetime, timedelta

from . import admit, match, signup
from . import normalize as N
from .extract import METHOD_RANK
from .store import J, turn


def _ts(s):
    try:
        return datetime.fromisoformat(s).timestamp()
    except (TypeError, ValueError):
        return 0.0


def log_change(conn, entity_id, kind, run_id, now, obs_id=None, field=None, old=None, new=None, detail=None):
    conn.execute(
        "INSERT INTO changes(entity_id, observation_id, run_id, kind, field, old, new, detail, at) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s)",
        (entity_id, obs_id, run_id, kind, field, J(old), J(new), J(detail), now))


# ---- identity ---------------------------------------------------------------------------
def _entity_conflicts(conn, profile, entity_id, fields):
    for o in conn.execute("SELECT fields FROM observations WHERE entity_id=%s", (entity_id,)):
        if match.conflict(profile, fields, o["fields"]):
            return True
    return False


def _siblings(conn, profile, source_id):
    """Entities this same site already lists under another id of its own. A site that gives two records two
    addresses says they are two things, however alike their names ('Spring 3' and 'Spring 4')."""
    if not source_id.startswith("site:"):
        return set()
    host = source_id.split("|", 1)[0] + "|"
    return {r["entity_id"] for r in conn.execute(
        "SELECT DISTINCT entity_id FROM observations WHERE profile=%s AND starts_with(source_id, %s) AND source_id <> %s",
        (profile.name, host, source_id))}


def resolve(conn, profile, fields, source_id=""):
    """-> (entity_id | None, how, review_candidates[(entity_id, score, detail)])."""
    siblings = _siblings(conn, profile, source_id)
    for key_fields in profile.dedup["strong_keys"]:
        kv = match.strong_key_value(profile, key_fields, fields)
        if not kv:
            continue
        rows = conn.execute(
            "SELECT DISTINCT o.entity_id FROM observation_keys k JOIN observations o ON o.id=k.obs_id "
            "JOIN entities e ON e.id=o.entity_id WHERE k.profile=%s AND k.key_name=%s AND k.key_value=%s "
            "AND e.status <> 'merged'", (profile.name, ",".join(key_fields), kv)).fetchall()
        # An entity whose facts conflict (another edition, another identifier) is not a candidate.
        # What is left must be exactly one listing; two or more means the key is shared, so it proves nothing.
        left = [r["entity_id"] for r in rows if r["entity_id"] not in siblings and not _entity_conflicts(conn, profile, r["entity_id"], fields)]
        if len(left) == 1:
            return left[0], "strong_key", []
    toks = match.tokens(N.label(fields.get(profile.name_field)))
    if not toks:
        return None, "new", []
    best, review = None, []
    for e in conn.execute("SELECT id, canonical FROM entities WHERE profile=%s AND status IN ('active','expired') "
                          "AND blocks && %s", (profile.name, toks)):
        if e["id"] in siblings:
            continue
        verdict, score, detail = match.decide(profile, fields, e["canonical"])
        if verdict == "merge" and (best is None or score > best[1]):
            best = (e["id"], score, detail)
        elif verdict == "review":
            review.append((e["id"], score, detail))
    if best:
        return best[0], "fuzzy", []
    return None, "new", sorted(review, key=lambda r: -r[1])[:3]


def _save_keys(conn, profile, obs_id, fields):
    conn.execute("DELETE FROM observation_keys WHERE obs_id=%s", (obs_id,))
    for key_fields in profile.dedup["strong_keys"]:
        kv = match.strong_key_value(profile, key_fields, fields)
        if kv:
            conn.execute("INSERT INTO observation_keys(obs_id, profile, key_name, key_value) VALUES (%s,%s,%s,%s) "
                         "ON CONFLICT DO NOTHING", (obs_id, profile.name, ",".join(key_fields), kv))


# ---- ingest -----------------------------------------------------------------------------
ROW = "_row"                   # key in an observation's evidence: what its list said when its page was last read


def ingest(conn, profile, cand, *, url, doc_key, priority, lead_url, content_hash, run_id, now, stats, origin=None,
           force_entity=None):
    """Save one candidate as an observation and bring its entity up to date. Safe to repeat.

    `force_entity` attaches the observation to that entity without matching: used for an event's own page,
    which is known to describe the listing it was reached from."""
    turn(conn, f"discover:{profile.name}")
    errors = profile.schema.validate(cand.fields)
    stamp = now.isoformat()
    origin = origin or url      # a saved file has no URL; its name still says where a fact came from
    evidence = {k: {**e, "source_url": origin, "observed_at": stamp} for k, e in cand.evidence.items()}
    obs = conn.execute("SELECT * FROM observations WHERE profile=%s AND source_id=%s",
                       (profile.name, cand.source_id)).fetchone()
    if obs:
        for k in evidence:   # an unchanged value keeps the time it was first seen
            if k != ROW and obs["fields"].get(k) == cand.fields.get(k) and k in obs["evidence"]:
                evidence[k] = obs["evidence"][k]
        changed = obs["fields"] != cand.fields or obs["closed"] != cand.closed
        conn.execute("UPDATE observations SET fields=%s, evidence=%s, valid=%s, errors=%s, closed=%s, content_hash=%s, "
                     "url=%s, priority=%s, last_seen=%s, last_fetched=%s WHERE id=%s",
                     (J(cand.fields), J(evidence), not errors, J(errors), cand.closed, content_hash, url, priority,
                      now, now, obs["id"]))
        if changed:
            _save_keys(conn, profile, obs["id"], cand.fields)
            stats["observations_updated"] += 1
        entity_id, created = obs["entity_id"], False
    else:
        if cand.closed:      # a closed listing we never saw is not news
            return
        entity_id, how, review = (force_entity, "detail_page", []) if force_entity else resolve(conn, profile, cand.fields, cand.source_id)
        created = entity_id is None
        if created:
            entity_id = conn.execute(
                "INSERT INTO entities(profile, status, created_at, updated_at, last_seen) VALUES (%s,'active',%s,%s,%s) RETURNING id",
                (profile.name, now, now, now)).fetchone()["id"]
            stats["new_entities"] += 1
        else:
            stats["merges"] += 1
        obs_id = conn.execute(
            "INSERT INTO observations(profile, source_id, entity_id, url, doc_url_key, lead_url, priority, fields, evidence, "
            "valid, errors, closed, content_hash, first_seen, last_seen, last_fetched) "
            "VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id",
            (profile.name, cand.source_id, entity_id, url, doc_key, lead_url, priority, J(cand.fields), J(evidence),
             not errors, J(errors), cand.closed, content_hash, now, now, now)).fetchone()["id"]
        _save_keys(conn, profile, obs_id, cand.fields)
        stats["observations_new"] += 1
        if not created:
            log_change(conn, entity_id, "merged", run_id, now, obs_id, detail={"how": how, "source_id": cand.source_id})
        for other, score, detail in review:
            conn.execute("INSERT INTO reviews(profile, observation_id, entity_id, score, detail, created_at) "
                         "VALUES (%s,%s,%s,%s,%s,%s) ON CONFLICT DO NOTHING",
                         (profile.name, obs_id, other, score, J(detail), now))
            stats["review_cases"] += 1
    if errors:
        stats["incomplete_candidates"] += 1
    rebuild_entity(conn, profile, entity_id, run_id, now, stats, created)


def rebuild_entity(conn, profile, entity_id, run_id, now, stats, created=False):
    """Recompute the canonical record from observations: authority, then method, then recency wins.
    Disagreeing values are kept under `provenance[field].alternatives`."""
    obs = conn.execute("SELECT * FROM observations WHERE entity_id=%s", (entity_id,)).fetchall()
    old = conn.execute("SELECT canonical FROM entities WHERE id=%s", (entity_id,)).fetchone()["canonical"]
    if not obs:
        return
    live = [o for o in obs if not o["closed"]] or obs
    canonical, prov = {}, {}
    closes = next((o["fields"][match.CLOSES] for o in live if o["fields"].get(match.CLOSES)), None)

    def opens_entries(o):
        """Its first day lies before entries close: some sites give the day entries open as the start. A site that
        gives a later first day knows the day of the thing itself, and is believed over it."""
        first, shut = match._day(o["fields"].get("startDate")), match._day(o["fields"].get(match.CLOSES) or closes)
        return bool(first and shut and first < shut)

    for prop in profile.schema.props:
        cands = []
        for o in live:
            if prop in o["fields"]:
                ev = o["evidence"].get(prop, {})
                cands.append(((prop in ("startDate", "endDate") and opens_entries(o), prop == signup.CLOSES and o["fields"].get(signup.KIND) == signup.BY_SUBMITTING, o["priority"], METHOD_RANK.get(ev.get("method"), 3), -_ts(ev.get("observed_at"))), o, ev))
        if not cands:
            continue
        cands.sort(key=lambda c: c[0])
        _, o, ev = cands[0]
        canonical[prop] = o["fields"][prop]
        alts, seen = [], {N.jdump(canonical[prop])}
        for _, other, oev in cands[1:]:
            v = other["fields"][prop]
            if N.jdump(v) not in seen:
                seen.add(N.jdump(v))
                alts.append({"value": v, "source_url": oev.get("source_url") or other["url"],
                             "observed_at": oev.get("observed_at"), "method": oev.get("method")})
        prov[prop] = {"value": canonical[prop], "source_url": ev.get("source_url") or o["url"], "original": ev.get("raw"),
                      "method": ev.get("method"), "observed_at": ev.get("observed_at"), "observation_id": o["id"],
                      **({"alternatives": alts} if alts else {})}
    if signup.KIND in profile.schema.props:     # how the closing date was meant goes with the closing date chosen
        canonical.pop(signup.KIND, None)
        prov.pop(signup.KIND, None)
        if signup.CLOSES in canonical:
            o = next(x for x in live if x["id"] == prov[signup.CLOSES]["observation_id"])
            canonical[signup.KIND] = o["fields"].get(signup.KIND) or "registration"
    for f, rule in profile.rules.items():       # another source knows it: it is not 'still to come'
        if rule.get("later") and canonical.get(f) not in (None, "", []):
            canonical.pop(rule["later"]["status"], None), prov.pop(rule["later"]["status"], None)
    for f in profile.settle(canonical) if profile.settle else ():
        prov.pop(f, None)
        if f in canonical:
            prov[f] = {"value": canonical[f], "method": "corrected"}
    admit.name_kind(profile, canonical)
    held = admit.judge(profile, canonical, live)
    published = not held and admit.sound(profile, canonical)
    last_seen = max(o["last_seen"] for o in obs)
    blocks = match.tokens(N.label(canonical.get(profile.name_field)))
    if created:
        log_change(conn, entity_id, "created", run_id, now, new=canonical)
    elif old != canonical:
        for f in sorted(set(old) | set(canonical)):
            if old.get(f) != canonical.get(f):
                log_change(conn, entity_id, "updated", run_id, now, field=f, old=old.get(f), new=canonical.get(f))
        stats["updated_entities"] += 1
    conn.execute("UPDATE entities SET canonical=%s, provenance=%s, published=%s, held=%s, blocks=%s, last_seen=%s, "
                 "updated_at=CASE WHEN canonical IS DISTINCT FROM %s THEN %s ELSE updated_at END WHERE id=%s",
                 (J(canonical), J(prov), published, held, blocks, last_seen, J(canonical), now, entity_id))


def sweep(conn, profile, now):
    """Join current records that turned out to be one: two sites, or two entries of one site, met at a time when one
    of them lacked the fact that shows it. Logged and undone like any other merge (`split_observation`)."""
    groups, n = {}, 0
    for e in conn.execute("SELECT e.id, e.canonical, array_agg(DISTINCT split_part(o.source_id, '|', 1)) FILTER (WHERE o.source_id NOT LIKE 'detail:%%') AS sites, array_agg(o.id) AS obs "
                          "FROM entities e JOIN observations o ON o.entity_id=e.id WHERE e.profile=%s AND e.status='active' "
                          "GROUP BY e.id, e.canonical ORDER BY e.id", (profile.name,)).fetchall():
        groups.setdefault(match.name_key(N.label(e["canonical"].get(profile.name_field))), []).append(e)
    for key, es in groups.items():
        kept = []
        for e in es if key else []:
            into = next((k for k in kept if match._same_occasion(profile, k["canonical"], e["canonical"], strict=bool(set(k["sites"] or []) & set(e["sites"] or [])))), None)
            if into is None:
                kept.append(e)
                continue
            for obs_id in e["obs"]:
                _move(conn, profile, obs_id, into["id"], "merged", now)
            n += 1
    return n


# ---- expiration -----------------------------------------------------------------------------
def expire(conn, profile, run_id, now, stats):
    """Expire by the profile's date field, or when every source says the listing is closed.
    This never looks at fetch results: a failed or blocked fetch cannot expire anything."""
    field = profile.expiration.get("field")
    grace = timedelta(days=profile.expiration.get("grace_days", 0))
    for e in conn.execute("SELECT id, status, canonical FROM entities WHERE profile=%s AND status IN ('active','expired')",
                          (profile.name,)).fetchall():
        closed = conn.execute("SELECT bool_and(closed) AS c FROM observations WHERE entity_id=%s", (e["id"],)).fetchone()["c"]
        end = N.to_aware(str(e["canonical"].get(field)), end_of_day=True) if field and e["canonical"].get(field) else None
        if end is None and admit.unset(e["canonical"]):              # no day of its own: over once nobody can register
            end = N.to_aware(str(e["canonical"][signup.CLOSES]), end_of_day=True) if e["canonical"].get(signup.CLOSES) else None
        elif end is None and field and e["canonical"].get("startDate"):              # only its first day is known
            end = max(filter(None, (N.to_aware(str(e["canonical"].get(k)), end_of_day=True) for k in ("startDate", signup.CLOSES) if e["canonical"].get(k))), default=None)
        due = bool(closed) or (end is not None and now >= end + grace)
        if due and e["status"] == "active":
            conn.execute("UPDATE entities SET status='expired', expired_at=%s WHERE id=%s", (now, e["id"]))
            log_change(conn, e["id"], "expired", run_id, now, detail={"closed": bool(closed), "field": field,
                                                                       "value": e["canonical"].get(field)})
            stats["expirations"] += 1
        elif not due and e["status"] == "expired":
            conn.execute("UPDATE entities SET status='active', expired_at=NULL WHERE id=%s", (e["id"],))
            log_change(conn, e["id"], "reactivated", run_id, now)


# ---- review decisions and reversible merges ----------------------------------------------------
def _move(conn, profile, obs_id, target_id, kind, now):
    obs = conn.execute("SELECT entity_id FROM observations WHERE id=%s", (obs_id,)).fetchone()
    src = obs["entity_id"]
    conn.execute("UPDATE observations SET entity_id=%s WHERE id=%s", (target_id, obs_id))
    left = conn.execute("SELECT count(*) AS n FROM observations WHERE entity_id=%s", (src,)).fetchone()["n"]
    stats = {k: 0 for k in ("updated_entities",)}
    if left == 0:
        conn.execute("UPDATE entities SET status='merged', merged_into=%s, published=false WHERE id=%s",
                     (target_id if kind == "merged" else None, src))
    else:
        rebuild_entity(conn, profile, src, None, now, stats)
    rebuild_entity(conn, profile, target_id, None, now, stats)
    log_change(conn, target_id, kind, None, now, obs_id, detail={"from_entity": src})


def decide_review(conn, profile, review_id, decision, now):
    r = conn.execute("SELECT * FROM reviews WHERE id=%s AND profile=%s", (review_id, profile.name)).fetchone()
    if not r or r["status"] != "open":
        raise ValueError(f"review {review_id} is not open")
    if decision == "merge":
        _move(conn, profile, r["observation_id"], r["entity_id"], "merged", now)
        status = "merged"
    elif decision == "separate":
        status = "kept_separate"
    else:
        raise ValueError("decision must be 'merge' or 'separate'")
    conn.execute("UPDATE reviews SET status=%s, decided_at=%s WHERE id=%s", (status, now, review_id))
    conn.execute("UPDATE reviews SET status='kept_separate', decided_at=%s WHERE observation_id=%s AND status='open'",
                 (now, r["observation_id"]))


def split_observation(conn, profile, obs_id, now):
    """Undo a merge: give one observation its own entity again."""
    o = conn.execute("SELECT entity_id FROM observations WHERE id=%s AND profile=%s", (obs_id, profile.name)).fetchone()
    if not o:
        raise ValueError(f"no observation {obs_id} in profile {profile.name}")
    new_id = conn.execute("INSERT INTO entities(profile, status, created_at, updated_at, last_seen) "
                          "VALUES (%s,'active',%s,%s,%s) RETURNING id", (profile.name, now, now, now)).fetchone()["id"]
    _move(conn, profile, obs_id, new_id, "split", now)
    conn.execute("UPDATE reviews SET status='kept_separate', decided_at=%s WHERE observation_id=%s AND status='open'",
                 (now, obs_id))
    return new_id
