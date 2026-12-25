<p align="center">
  <img src="docs/assets/banner.svg" alt="Orbweaver. Spins a web. Catches events." width="100%">
</p>

<p align="center">
  <b>A crawler that works out how an event site is built, then keeps one clean, current directory of what's on.</b>
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12_to_3.14-F2B441?style=flat-square&labelColor=16213A" alt="Python 3.12 to 3.14">
  <img src="https://img.shields.io/badge/storage-PostgreSQL-5CC8B0?style=flat-square&labelColor=16213A" alt="Storage: PostgreSQL">
  <img src="https://img.shields.io/badge/data-schema.org_Event-F26B5E?style=flat-square&labelColor=16213A" alt="Data: schema.org Event">
  <img src="https://img.shields.io/badge/LLM_calls-none-AFC0E6?style=flat-square&labelColor=16213A" alt="No LLM calls">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#everyday-commands">Commands</a> ·
  <a href="#make-it-yours">Make it yours</a> ·
  <a href="#crawl-responsibly">Crawl responsibly</a> ·
  <a href="docs/discovery-engine.md">Engine docs</a>
</p>

---

Meetups, summits and hackathons are scattered across dozens of sites. Each site has its own layout, many list the same event, and some never say when registration closes.

Give Orbweaver a web address. It finds where the site keeps its list, reads every event, merges the repeats and holds back anything it can't back up. You don't write a parser for each site.

<p align="center">
  <img src="docs/assets/terminal.svg" alt="Orbweaver learns luma.com/bengaluru in 15 seconds, then saves 8 new events in 6 seconds" width="92%">
</p>
<p align="center"><sub>Output from a real run on 26 December 2026, trimmed to fit.</sub></p>

## Why Orbweaver

| What it does | How |
| --- | --- |
| **Learns each site once** | It opens a site in a browser, finds the list or data call behind the page, and remembers it. Later runs rarely need the browser. |
| **Sorts by meaning** | You describe the events you want in plain English. A 67 MB model on your own machine compares each event with your descriptions. |
| **Improves with your votes** | Mark an event up or down, and the next run judges similar events by it. |
| **Doesn't guess** | "Dates to be announced" is saved as *not announced*. A missing required fact keeps the event out of the directory. |
| **Merges repeats** | The same event on several sites becomes one record, and every source stays traceable. Merges can be undone. |
| **Survives crashes** | Each record is saved as it's read. Restart within 12 hours and the run continues where it stopped. |

## How it works

```mermaid
flowchart LR
    A([Site address]) --> B[Learn<br/>find the list]
    B --> C[Harvest<br/>read each event]
    C --> D{One of the<br/>kinds you want?}
    D -- no --> X[Held back<br/>with the reason]
    D -- yes --> E[Merge<br/>repeats]
    E --> F{Key facts<br/>present?}
    F -- no --> X
    F -- yes --> G([Directory<br/>JSON · CSV · ICS])
    X -. your votes .-> D
```

Held events stay in the database and are judged again after each harvest, so a fact that turns up later can let them in.

## Quick start

You need **Python 3.12 to 3.14** and a running **PostgreSQL**.

**1. Install**

```bash
git clone https://github.com/Yogesh-Dubey-Ayesavi/orbweaver.git
cd orbweaver
python3.13 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[all]"
playwright install chromium
```

**2. Set up**

```bash
createdb brabble_discover
cp .env.example .env        # then set AGENT_NAME to a name of your own
discover validate --all     # checks every profile without touching the network
```

**3. Catch some events**

```bash
discover learn   --profile public_events https://luma.com/bengaluru
discover harvest --profile public_events --new 20
discover export  --profile public_events --format csv --out events.csv
```

The sentence model downloads once, the first time it's needed. After that it works offline.

> [!TIP]
> On a laptop with 8 GB of memory, start with `--workers 2 --browsers 1` when learning many sites. Each browser takes a few hundred MB.

## Everyday commands

| I want to… | Run |
| --- | --- |
| Learn every site a profile lists | `discover learn --profile public_events --from-profile` |
| Collect what's new | `discover harvest --profile public_events` |
| Stop after about 50 new events | `discover harvest --profile public_events --new 50` |
| Walk whole sites, beyond their lists | `discover crawl --profile hackathons` |
| See why something was held back | `discover audit --profile public_events` |
| Teach it what belongs | `discover teach --profile public_events --up LINK --down LINK` |
| See which facts each site gives | `discover coverage --profile public_events` |
| Put events in a calendar | `discover export --profile public_events --format ics --out events.ics` |

`discover --help` lists the rest.

## Make it yours

What Orbweaver looks for is set in a **profile**, a YAML file, not in code.

| Profile | Looks for | Sources listed |
| --- | --- | ---: |
| [`public_events`](profiles/public_events.yaml) | 50 kinds of startup, tech, professional and student events | 152 |
| [`hackathons`](profiles/hackathons.yaml) | Hackathons, with deadlines, rounds and prizes | 50 |
| [`competitions`](profiles/competitions.yaml) | Student competitions and quizzes | 7 |
| [`jobs`](profiles/jobs.yaml) | Job postings (early) | 2 |
| [`grants`](profiles/grants.yaml) | An example built on a custom JSON Schema | – |

To want something new, describe it in [`event_types.yaml`](profiles/kinds/event_types.yaml):

```yaml
wanted:
  Founders' Meetups: A meetup where startup founders meet each other.
  Climate Hack Nights: An evening where people build climate projects together.
```

To add a whole new category, follow [Add another category](docs/discovery-engine.md#add-another-category-configuration-only).

<details>
<summary><b>How accurate is the sorting?</b></summary>

<br>

Measured on 557 hand-labelled events, each judged by a version that hadn't seen its label:

| | Result |
| --- | ---: |
| Right overall | 94% |
| Wanted events kept | 179 of 194 |
| Unwanted events let in | 18 of 363 |

The yes-or-no answer is more reliable than the exact kind: an AI meetup may be filed under "AI Learning Sessions".

</details>

<details>
<summary><b>Settings</b></summary>

<br>

| Setting | Default | What it does |
| --- | --- | --- |
| `AGENT_NAME` | none, required | The name the crawler gives to sites. Names of well-known bots are refused. |
| `DISCOVER_DATABASE_URL` | `postgresql:///brabble_discover` | Where records are kept. Set it in the shell. |
| `DISCOVER_BROWSERS` | half the cores, 1 to 3 | Browsers open at once |
| `DISCOVER_DB_SAVERS` | 8 | Connections used for saving |

</details>

<details>
<summary><b>Project map</b></summary>

<br>

```text
src/brabble/engine/    the crawler
  crawler.py           the one way pages are read: requests, shared browsers, page cache
  learn.py             works out how a site serves its list
  sites.py             harvests every learned site
  explore.py           walks whole sites from sitemaps and links
  extract.py           turns a page into fields
  facts.py             fills gaps, and tells "not announced" from "not stated"
  kinds.py             sorts by meaning, learns from votes
  match.py             decides when two records are one event
  admit.py             decides what may be listed
  runs.py              resumes a run that was cut off
profiles/              what to look for, and where
tests/                 offline tests on saved pages
docs/                  the engine in depth
```

The Python package is named `brabble`, after the directory it was built for. Its older collectors (`brabble --help`) read saved posts, emails and feeds.

</details>

## Tests

```bash
python -m pytest
```

The tests use saved pages and start their own private PostgreSQL, so your data isn't touched. The sentence model is downloaded first if it's missing.

## Crawl responsibly

- **You choose the sites.** Check each site's terms before you crawl it, and before you republish what you collect.
- **`robots.txt` is not checked by default.** Set `crawl.respect_robots: true` in a profile to follow it. Do this before running Orbweaver on a server or a schedule.
- **It uses its own name.** Learning and harvesting send one request at a time to each site.
- **Listings can contain personal details.** Collected sheets and databases are kept out of git. Keep them private.
- **Sites make mistakes.** Confirm dates, prizes and eligibility with the organiser before relying on them.

## Credits

Built for the [Brabble](https://brabble.ai) directory. The `robots.txt` parser and the older collectors’ event reader come from [Mapsee](https://github.com/tophe112-source/mapsee-aggregator) (MIT). Sorting uses [bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5), and dates are read with [spaCy](https://spacy.io).
