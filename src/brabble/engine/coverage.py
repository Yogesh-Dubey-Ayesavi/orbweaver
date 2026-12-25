"""How complete the records of each site are: the number to watch when the extraction changes."""
from collections import defaultdict

from . import facts, signup
from .learn import site


def rows(conn, profile, only=None):
    """[(site, {held, listed, fact: records with it})], most records first. A text counts when it is more than a stub."""
    say = facts.said_as(profile)
    wanted = [f for f in (signup.CLOSES, *say) if f in profile.schema.props]
    out = defaultdict(lambda: dict.fromkeys(("held", "listed", *wanted), 0))
    for e in conn.execute("SELECT canonical, published FROM entities WHERE profile=%s AND status='active' AND canonical->>'url' LIKE 'http%%'", (profile.name,)):
        c = e["canonical"]
        if only and not any(o in c["url"] for o in only):
            continue
        for name in (site(c["url"]), "ALL"):
            r = out[name]
            r["held"] += 1
            r["listed"] += e["published"]
            for f in wanted:
                r[f] += bool(c.get(f)) and (say.get(f, {}).get("as") != "prose" or len(str(c[f])) >= facts.STUB)
    return sorted(out.items(), key=lambda kv: -kv[1]["held"])


def report(conn, profile, only=None):
    got = rows(conn, profile, only)
    if not got:
        return "no records"
    wanted = [k for k in got[0][1] if k not in ("held", "listed")]
    lines = [f"{'site':28} {'records':>7} {'listed':>6}  " + " ".join(f"{w.split('_')[-1][:11]:>11}" for w in wanted)]
    for name, r in got[:40]:
        lines.append(f"{name[:28]:28} {r['held']:7} {r['listed']:6}  " + " ".join(f"{100 * r[w] / r['held']:10.0f}%" for w in wanted))
    return "\n".join(lines)
