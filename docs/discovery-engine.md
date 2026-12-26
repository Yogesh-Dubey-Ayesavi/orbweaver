# Discovery engine

For most uses a [recipe](../README.md#write-a-recipe) is enough; this page is about the full profiles underneath.

One engine finds opportunities from many sources, merges the duplicates and keeps the records current. What it collects is decided by a versioned YAML **profile**, not by code. `profiles/hackathons.yaml` and `profiles/jobs.yaml` run on the same engine, and `profiles/grants.yaml` runs from a custom JSON Schema and a saved announcement.

Code: `src/brabble/engine/`. Command: `discover`.

## Run it

    python -m pip install -e .                       # includes spaCy's small English model (CPU, offline)
    export DISCOVER_DATABASE_URL=postgresql://user@host/db      # optional: without it, records go to data/orbweaver.db (SQLite)
    export AGENT_NAME=<a name that is yours>        # sent as "<name>/1.0 (personal event reader)"

    discover validate --all                         # profiles and schemas, no network
    discover run --profile hackathons.yaml          # discover + refresh one profile
    discover run --profile jobs.yaml
    discover run --all                              # all profiles; a URL is fetched once and shared
    discover run --profile grants --input notes/    # also read saved announcements, e-mails, .txt, .jsonl
    discover worker --all                           # loop: discover and refresh when each profile's schedule says so
    discover export --profile hackathons --format json|csv|ics [--include-leads] [--history]
    discover review list --profile hackathons       # borderline matches waiting for a person
    discover review decide --profile hackathons 3 merge|separate
    discover unmerge --profile hackathons 17        # give one observation its own entity again
    discover learn --profile hackathons --file sites.txt   # add sites: bare addresses, one per line
    discover harvest --profile hackathons           # collect from the list pages of every learned site
    discover crawl --profile hackathons --pages 200 # walk whole sites from their sitemaps and links
    discover evaluate --profile jobs tests/fixtures/engine/labeled_pairs.json

`robots.txt` is **not** read by default (`crawl.respect_robots: false`; this is a personal local tool). Set it to `true` in a profile to use the vendored RFC 9309 parser. Blocked and failing sources are recorded and the run continues.

## What a run does

1. **Load and validate** the profile: schema, field references, parsers, selectors, regexes, schedules, matching rules. Errors read `jobs: fields.identifier.from: 'x' is not another property of the schema`. (`profile.py`)
2. **Discover URLs** from the profile's sources, sitemaps, RSS/Atom, `rel=next` and `?page=N` links, relevant links, and saved local documents. Domain, depth and page budget limits apply. (`discover.py`, `run.py`)
3. **Queue and fetch**: URLs normalized (tracking parameters dropped, identifying ones kept), one fetch per URL, conditional requests (ETag, Last-Modified), stored documents reused, per-host delay, bounded retries, redirects followed. (`urls.py`, `fetch.py`)
4. **Extract candidates**: JSON-LD, Microdata, RDFa, embedded JSON, then metadata, selectors, XPath, regex, aliases and `map` rules over visible text. No models. (`extract.py`)
5. **Normalize and validate**: dates to ISO (UTC when a zone is known, a date stays a date), money to `USD 25000`, URLs cleaned. Unknown stays empty. Records that fail the schema are kept as **leads** and not exported. (`normalize.py`)
6. **Resolve identity and merge**: update a known observation, else strong keys, else weighted fuzzy match with vetoes, conflicts, and a review band. Concurrent runs serialize per profile with an advisory lock. (`match.py`, `ingest.py`)
7. **Refresh and export**: known listings are refetched, changes logged, records expired by the profile's rule. (`run.py`, `export.py`)

Every run prints: elapsed time, URLs discovered, pages fetched / not modified / reused / blocked / failed, documents with candidates, candidates, new entities, updated entities, merges, review cases, expirations. Downloads and extraction are counted separately.

## Walking whole sites

`discover crawl` goes past the list pages (`explore.py`). It covers every site that was given to `learn`, including those whose lists could not be read; blocked and retired sites are skipped. No site has rules of its own.

1. **Sitemaps.** The ones `robots.txt` names, else the usual addresses (`/sitemap.xml`, `/sitemap_index.xml`, `/wp-sitemap.xml`, ...). Indexes are opened and `.gz` files unpacked, up to 40 files and 60,000 addresses a site.
2. **Links.** Every page read adds its own links. A link that leaves the site for a record's own website is read one page deep.
3. **Order.** Addresses that name the subject, sit where known records sit, or changed lately come first. Shapes of address (`/events/*`) that give records move up; a shape that gives none in 12 pages moves down. Log-in, account, profile and policy pages are never requested.
4. **Reading.** A page counts only if it describes exactly one record that is still to come. Pages that list many only give links. Where pages are empty until a script runs, the data call found by `learn` is asked for the record by the key in the address.
5. **Memory.** The queue is in `site_pages`. Each run goes on where the last one stopped. A list is read again after a day, a live record after 3 days, a past one after a year, and any page sooner when its sitemap says it changed.

`--pages` is a budget per site and run; a site that is still giving records may use up to three times that. Four refusals in a row end a site's walk for that run. What is found passes the same matching and the same rules below.

## What may be listed

The profile's `admission` block decides. Everything that fails is **held**: kept in the database, left out of every export, and judged again after each harvest, so a fact found later lets it in and a stricter rule trims what is there. `discover audit --profile hackathons.yaml` prints the reasons.

1. **Right kind of thing.** A record proves its category by its own words, by its own page, or by a list whose records mostly do. Turning up in a search proves nothing. Text that every page of a site repeats ("Join hackathon" buttons, slogans, site names) proves nothing either. It is held when its name or description says it is something else (`discovery.doubts`: quiz, webinar, grant, ...), or when it describes itself at length and never mentions the subject.
2. **Key facts.** Every `must_have` field, one of each `one_of` group, and at least `min_important` of the `important` fields. Filler does not count: "Join Foo" is not a description, a bare link is not a location.
   Where and until when one signs up is read from each event's own page (`signup.py`): the address behind its Register/Apply/Join button, or the page itself when the button opens in place. Account pages, adverts, chat channels and any link three or more events share are not taken. A closing date is taken only where one is stated as such; if the event's page states none, the page its sign-up link leads to is read as well.
3. **Believable dates.** A first day further off than `max_ahead` is a typing error; a closing date nine months before the start belongs to another year.

A page that is read again and no longer proves its category loses its place. A page that could not be read changes nothing.

Repeats: one name with the same first or last day and no contradiction about the place is one event (some sites give the day entries open as the start date). The same name at the same address is one event even if its dates moved, up to 120 days.

## Profile reference

    name, version                 versioned; a different version re-extracts (the cache key includes it)
    schema:
      vocabulary: https://schema.org/Event     # a type from src/brabble/engine/vocab/schemaorg.json (with inheritance)
      json_schema: schemas/x.json              # OR a file; applied to records exactly as written
      select: [...]                            # optional: keep only these vocabulary properties
      extensions: {prop: <JSON Schema fragment>}
      required: [...]
    sources: [{url, priority, type, item_selector, include, exclude, fields}]   # lower priority number = more authoritative
    inputs: [paths or globs of saved documents]
    discovery: {include, exclude, max_pages_per_run, max_depth, allow_domains, item_selector}
    fields: {prop: {aliases, selectors, xpath, regex, attribute, parser, map, from, template, override}}
    deduplication: {strong_keys, compare, conflicts, thresholds, min_fields, date_window_days, date_veto_days, veto_fields, name_field}
    schedule: {discover_every, refresh_every}
    expiration: {field, grace_days, undated}     # undated: keep = records need no date; only a passed `field` ends them
    admission: {strict, must_have, one_of, important, min_important, block, max_ahead}
    crawl: {min_delay, timeout, retries, workers, reuse_seconds, respect_robots, default_timezone, timezone_abbreviations, proxy, no_proxy}

Rules fill what structured data left empty (`override: true` replaces it). Aliases are text labels and also JSON keys. `means` is a sentence saying what the field is: names a site uses that match nothing else are compared with it by meaning. `from` reads another field, `template` builds a value from a JSON item's keys (`https://{slug}.example/`), `map` turns text into an enum value. A **source** can replace any rule, give its own `include`/`exclude`, and name an `item_selector` when a listing is a page of cards. Parsers (a fixed list, never code): `text list datetime date date_start date_end number integer money boolean url`.

Matching: strong keys (all parts present, none a shared homepage, one non-conflicting entity) → fuzzy `compare` (RapidFuzz; dates by proximity) with `conflicts` (another edition or id never merges), date vetoes, per-field `min`, and `thresholds` (`merge` / `review`). Two agreeing facts merge only if one is a date. The canonical record is rebuilt from observations (authority, then method, then recency); disagreements stay under `provenance.<field>.alternatives`; every change is in `changes`.

Expiration looks only at the profile's date field and at a listing that a **successful** fetch shows as closed (`exclude` terms near the top of the page). A failed or blocked fetch never expires anything.

Tables: `profiles sources queue documents extractions entities observations observation_keys changes reviews runs`. An observation row is the source link: it joins one source page to one entity.

## Add another category (configuration only)

1. Copy a profile. Pick `schema.vocabulary` (add a type to `vocab/schemaorg.json` if needed) or point `json_schema` at your own file.
2. List `sources` (and `inputs`), the `include`/`exclude` words, and `fields` rules for what the pages do not give structurally.
3. Choose `strong_keys`, `compare` and `conflicts`, and an `expiration.field`.
4. `discover validate --profile yours.yaml`, then `discover run --profile yours.yaml`. Nothing in `src/` changes; a test fails if the engine ever names a category.

## Tests

    python -m pytest tests/test_engine.py       # fixtures only, on SQLite; ORBWEAVER_TEST_DB=postgres for a private PostgreSQL

Fixtures are saved pages in `tests/fixtures/engine/sites/` plus `labeled_pairs.json`. They prove behavior; they say nothing about whether a live site works today.

## Live check, 2026-12-19 (AGENT_NAME of our own, 2 s per host, budget 14-16 pages per run)

| Source | Result |
| --- | --- |
| `mlh.io/seasons/2027/events` (redirects to www.mlh.com) | works: 24 of 24 cards valid, via source-level `item_selector`. The site root and `mlh.io/` give marketing pages, no events. |
| `devfolio.co/hackathons` | works: 28 of 28 valid from embedded JSON. The site root gives marketing pages only. |
| MLH and Devfolio together | 55 candidates, 53 entities; two events listed on both sites merged (Techacks 5.0, Makeathon 9.0). |
| `jobs.lever.co/palantir` | works: 28 postings over two runs, JSON-LD, no wrong merges. No `validThrough`, so these never expire by date. |
| `boards.greenhouse.io/anthropic` | reachable; pages have no JSON-LD. The source-level rules read title, location and id correctly (4 of 4 valid on a trial with `include: [engineer]`), but the shipped include terms matched no title on page 1 and the page numbers are JS buttons, so it yielded 0 jobs. |

## Not supported

PDF documents (fetched, counted as unsupported); pages that need a browser to render; spaCy matchers (optional in the brief) are not wired in; job postings with no identifier and similar titles will mostly go to review rather than merge.

## The crawler layer and speed

`engine/crawler.py` is the one way `learn`, `seek`, `harvest` and `crawl` read pages: `web.fetch(url)`, `web.request(method, url)`, `web.visit(url)` (in a browser). It sends one request at a time to each host, keeps pages already read in the run (64 MB, 30 minutes), and shares a few browsers. `discover run` still uses `HttpFetcher` directly.

| Setting | Default | What it does |
| --- | --- | --- |
| `--workers` | 32 for harvest and crawl | websites read side by side |
| `--browsers` or `DISCOVER_BROWSERS` | half the cores, 1 to 3 | browsers open at once; each takes a few hundred MB |
| `DISCOVER_DB_LOCK_TIMEOUT` | 600 | SQLite: seconds a save waits for its turn to write |
| `DISCOVER_DB_SAVERS` | 8 | connections kept open for saving records |

## Proxies

`engine/proxy.py` decides which way requests go out. It is asked each time a run starts, so nothing about it is fixed at install time. `run`, `learn`, `seek`, `harvest`, `crawl`, `worker`, `teach` and `audit` take it on the command line:

    discover harvest --profile hackathons --proxy http://host:8080 --no-proxy intranet.example.com

Order: `--proxy`, then the profile's `crawl.proxy` (`${NAME}` is filled in from the environment), then `ORBWEAVER_PROXY`, `HTTPS_PROXY`, `ALL_PROXY`, `HTTP_PROXY`. `none` means no proxy. The README lists the accepted addresses and what goes through.

- `proxy.py` makes the only HTTP session in the code, and `render.py` starts the only browser; both take the same `Proxy`. A test fails if another file opens a connection of its own.
- `HttpFetcher`, `Renderer` and `Crawler.for_profile` look in the environment when they are given none, so code that forgets to pass a proxy still uses the one set there.
- The proxy is taken out of the profile's spec before that is saved in the `profiles` table, since it may hold a password.
- `discover run` reads all its profiles through one connection setting. Profiles with different proxies have to be run one at a time.
- `discover worker` reads the environment it was started with. Restart it after changing `.env`.

## Speed of a harvest

Each harvest prints the seconds spent on lists, details and sign-up pages.
