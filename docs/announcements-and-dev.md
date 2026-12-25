# Brabble announcement trial

Use Python 3.12. No trained model or GPU is required.

    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install -r requirements.txt
    python extract.py examples.jsonl
    python discover.py --feed feed.xml > feed.jsonl
    python extract.py feed.jsonl
    python discover.py --dev > dev.jsonl
    python extract.py dev.jsonl > candidates.jsonl

Input is one JSON object per line with source, optional title and text. Use text from permitted feeds, organizers or authorized exports. The examples are short reconstructions of the referenced announcements. They are not a bulk social feed. No LinkedIn crawler is included. The DEV adapter checks site rules, reads the active section and follows up to eight links. The local feed example is fictional.

Optional X adapter. Only run if you have developer access and accept X usage charges. Set X_BEARER_TOKEN privately in your environment. The command makes one recent-search request with up to 10 results. It was not run against a paid account.

    python discover.py --x-query 'hackathon (online OR virtual) (register OR deadline) -is:retweet' > x.jsonl
    python extract.py x.jsonl

The parser only extracts candidate facts. It does not resolve negation, infer missing years, handle image-only flyers, identify every event title or verify payout claims. Never publish from the parser alone. A generic deadline stays unassigned. When stages differ, store the format and fee per stage. Review multiple or conflicting deadlines. Recheck terms and original event pages before publishing.

benchmark.json contains limited extracted fields from three DEV pages and ten previously downloaded Unstop pages. The median covers 10 warm in-memory passes over all 13 texts and excludes download, HTML cleaning and startup. The input for DEV includes an online label from the directory. The parser was tuned on these examples, so this is not a held-out accuracy estimate.

Brabble-Opportunities.json is a reviewed snapshot. It includes 19 prior remote records, one hackathon traced from X to its organizer, three new DEV challenges, and separate notes on events excluded from the remote list. Dates without a time remain date-only. Social posts supplied leads. The reviewed file includes human-readable details and corrections beyond the parser output. Rerunning the script will not regenerate the reviewed snapshot. See the method field on each event.

robots_txt.py and LICENSE come from https://github.com/tophe112-source/mapsee-aggregator. No automatic posting, account login or scheduled job is enabled.
