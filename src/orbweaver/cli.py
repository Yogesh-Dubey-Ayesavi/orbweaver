"""`orbweaver`: check, try and run a recipe."""
import argparse
import json
import sys

from brabble.engine import proxy as proxies

from . import recipe as recipes
from .core import Orbweaver


def show(v):
    print(json.dumps(v, indent=2, ensure_ascii=False, default=str))


def main(argv=None):
    ap = argparse.ArgumentParser(prog="orbweaver", description="Say what you want and where to look, get clean records back.")
    ap.add_argument("--database", help="a SQLite file, or postgresql://... (default: DISCOVER_DATABASE_URL, else orbweaver.db beside the recipe)")
    sub = ap.add_subparsers(dest="cmd", required=True)

    def add(name, text):
        p = sub.add_parser(name, help=text)
        p.add_argument("recipe", help="the recipe's YAML file")
        return p
    add("check", "is the recipe sound? asks nothing of the network")
    p = add("preview", "read one source and show what the recipe finds; saves nothing")
    p.add_argument("--source", help="an address to try, instead of the recipe's first"); p.add_argument("--limit", type=int, default=5); p.add_argument("--steps", action="store_true", help="show how the site was read")
    p = add("run", "learn the sources, then collect from them")
    p.add_argument("--new", type=int, help="stop after about this many new records"); p.add_argument("--relearn", action="store_true", help="look at every source afresh")
    p = add("records", "what was collected")
    p.add_argument("--format", choices=["json", "csv"], default="json"); p.add_argument("--limit", type=int); p.add_argument("--expired", action="store_true")
    add("held", "what was read and kept off the list, and why")
    p = add("snapshot", "write records to a file, for you to correct")
    p.add_argument("--limit", type=int, default=50); p.add_argument("--file", help="where to (default: <name>.snapshot.yaml beside the recipe)")
    p = add("learn", "learn from the snapshot you corrected, or from examples you wrote")
    p.add_argument("--file", help="where it is (default: <name>.snapshot.yaml beside the recipe)")
    for name in ("preview", "run", "learn"):
        proxies.options(sub.choices[name])
    a = ap.parse_args(argv)

    try:
        with Orbweaver(a.recipe, a.database, out=(lambda m: print(m, file=sys.stderr, flush=True)) if a.cmd == "run" else None,
                       proxy=getattr(a, "proxy", None), no_proxy=getattr(a, "no_proxy", None)) as o:
            if a.cmd == "check":
                print(f"ok  {o.name}: {len(o.profile.sources)} source(s), fields {', '.join(o.fields)}")
            elif a.cmd == "preview":
                got = o.preview(a.source, a.limit)
                show(got if a.steps else {k: v for k, v in got.items() if k != "steps"})
            elif a.cmd == "run":
                show(o.run(a.new, a.relearn))
            elif a.cmd == "records":
                sys.stdout.write(o.csv()) if a.format == "csv" else show(o.records(a.limit, include_expired=a.expired))
            elif a.cmd == "held":
                show(o.held())
            elif a.cmd == "snapshot":
                path = o.snapshot(a.file, a.limit)
                print(f"wrote {path}\nCorrect what is wrong in it, then run: orbweaver learn {a.recipe}")
            elif a.cmd == "learn":
                show(o.learn(a.file))
    except recipes.RecipeError as e:
        sys.exit("this cannot be done:\n  " + "\n  ".join(e.problems))
    except proxies.ProxyError as e:
        sys.exit(str(e))
    return 0


if __name__ == "__main__":
    sys.exit(main())
