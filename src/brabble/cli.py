"""Command-line entry point: `brabble <command> [options]`."""
import importlib
import sys

COMMANDS = {
    "discover": ("brabble.engine.cli", "Profile-driven opportunity discovery engine (hackathons, jobs, ...)"),
    "crawl": ("brabble.crawl.runner", "Crawl the pages in data/sources.json or --url"),
    "collect": ("brabble.collect.inbox", "Turn saved posts, emails and feeds in data/inbox into review candidates"),
    "extract": ("brabble.collect.announcements", "Parse announcement records from a .jsonl file"),
    "listing": ("brabble.listing.pilot", "Scrapy crawl of public listing pages (JSON-LD events)"),
    "mlh": ("brabble.discover.mlh", "Read an MLH directory page into a candidates CSV"),
    "dev-feed": ("brabble.discover.dev_feed", "DEV challenge directory, RSS/Atom feed or X search leads"),
    "remote": ("brabble.discover.remote", "Remote-hackathon extraction trial"),
}


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("-h", "--help") or argv[0] not in COMMANDS:
        print("usage: brabble <command> [options]\n\ncommands:")
        for name, (_, help_) in COMMANDS.items():
            print(f"  {name:<9} {help_}")
        return 0 if not argv or argv[0] in ("-h", "--help") else 2
    module = importlib.import_module(COMMANDS[argv[0]][0])
    return module.main(argv[1:])


if __name__ == "__main__":
    sys.exit(main())
