"""Settings read from the environment, with a project-root .env as fallback.

The crawler identifies itself with AGENT_NAME. It is never hard-coded: set it in
.env (see .env.example) or export it in the shell.
"""
import os
import re

from . import ROOT

_LINE = re.compile(r"^\s*(?:export\s+)?([A-Za-z_][A-Za-z0-9_]*)\s*=\s*(.*?)\s*$")


def load_env(path=ROOT / ".env"):
    """Load KEY=VALUE lines into os.environ. Real environment variables win."""
    if not path.is_file():
        return
    for line in path.read_text(encoding="utf-8").splitlines():
        m = _LINE.match(line)
        if not m or line.lstrip().startswith("#"):
            continue
        key, value = m.groups()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        os.environ.setdefault(key, value)


# Product tokens of well-known crawlers. Sites whitelist or blacklist these by name in robots.txt, and
# some serve different content to them, so requests under one of these names would pass as that crawler.
# The crawler refuses to run as any of them.
RESERVED_TOKENS = frozenset({
    "googlebot", "google-extended", "googleother", "adsbot-google", "bingbot", "msnbot", "bingpreview",
    "slurp", "duckduckbot", "baiduspider", "yandexbot", "applebot", "facebookexternalhit", "twitterbot",
    "linkedinbot", "slackbot", "pinterestbot", "oai-searchbot", "gptbot", "chatgpt-user", "claudebot",
    "claude-web", "claude-searchbot", "claude-user", "anthropic-ai", "perplexitybot", "perplexity-user",
    "ccbot", "bytespider", "amazonbot", "meta-externalagent", "mj12bot", "semrushbot", "ahrefsbot",
})


def agent_name() -> str:
    load_env()
    name = os.environ.get("AGENT_NAME", "").strip()
    if not name:
        raise SystemExit("AGENT_NAME is not set. Add AGENT_NAME=<crawler name> to .env.")
    if product_token(name) in RESERVED_TOKENS:
        raise SystemExit(
            "AGENT_NAME is the name of a well-known search-engine or platform crawler. "
            "Requests under that name would borrow its robots.txt permissions. "
            "Pick a name that is your own (for example BrabbleReader) in .env."
        )
    return name


def product_token(name: str) -> str:
    """The robots.txt product token: the leading run of letters, '_' and '-', lowercased."""
    m = re.match(r"[a-z_-]+", name.lower())
    if not m:
        raise SystemExit("AGENT_NAME must start with a letter.")
    return m.group(0)
