<p align="center">
  <img src="docs/assets/banner.svg" alt="Orbweaver. Spins a web. Catches what you ask for." width="100%">
</p>

<p align="center">
  <b>A general-purpose crawler you tune with one short YAML file.</b><br>
  Say what you want and where to look. Get clean, structured records back.
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12_to_3.14-F2B441?style=flat-square&labelColor=16213A" alt="Python 3.12 to 3.14">
  <img src="https://img.shields.io/badge/storage-PostgreSQL-5CC8B0?style=flat-square&labelColor=16213A" alt="Storage: PostgreSQL">
  <img src="https://img.shields.io/badge/API-Python-F26B5E?style=flat-square&labelColor=16213A" alt="API: Python">
  <img src="https://img.shields.io/badge/LLM_calls-none-AFC0E6?style=flat-square&labelColor=16213A" alt="No LLM calls">
</p>

<p align="center">
  <a href="#quick-start">Quick start</a> ·
  <a href="#write-a-recipe">Write a recipe</a> ·
  <a href="#use-it-from-python">Python</a> ·
  <a href="#how-it-works">How it works</a> ·
  <a href="#crawl-responsibly">Crawl responsibly</a>
</p>

---

Offers, places, events, products: the web is full of lists, and every site lays them out differently. Orbweaver works out each layout by itself, so you describe the records you want and never write a parser.

This is a complete recipe:

```yaml
name: books
find: Books for sale with their price.
sources:
  - https://books.toscrape.com/
fields:
  title: The title of the book
  price: {is: What it costs, type: money}
  stock: {is: Whether it can be bought now, also: [availability]}
need: [title, price]
```

<p align="center">
  <img src="docs/assets/terminal.svg" alt="Orbweaver learns a book shop in 25 seconds, finds its 1000 books on 50 pages and saves the 30 asked for" width="92%">
</p>
<p align="center"><sub>Output from a real run on 26 December 2026, trimmed to fit.</sub></p>

## Why Orbweaver

| What it does | How |
| --- | --- |
| **Learns each site once** | It opens a site in a browser, finds the list or data call behind the page, works out the paging, and remembers it. |
| **Reads your descriptions** | A field called "opening times" on a site can fill the `hours` you described as "When it is open". A 67 MB model on your own machine does the matching. |
| **Doesn't guess** | A value it isn't sure of is left empty. A record without the facts you need is held back, with the reason. |
| **Learns from votes** | Mark records as wanted or not, and everything is judged again by them. |
| **Merges repeats** | The same thing on several pages becomes one record that keeps all its sources. |
| **Survives crashes** | Each record is saved as it's read. Restart within 12 hours and the run continues where it stopped. |

## Quick start

You need **Python 3.12 to 3.14** and a running **PostgreSQL**.

```bash
git clone https://github.com/Yogesh-Dubey-Ayesavi/orbweaver.git
cd orbweaver
python3.13 -m venv .venv && source .venv/bin/activate
python -m pip install -e ".[all]"
playwright install chromium

createdb brabble_discover
cp .env.example .env        # then set AGENT_NAME to a name of your own
```

Now try a recipe. `preview` reads one source, shows what it finds and saves nothing:

```bash
orbweaver preview recipes/books.yaml
orbweaver run     recipes/books.yaml --new 30
orbweaver records recipes/books.yaml --format csv > books.csv
```

The model downloads once, the first time it's needed. After that it works offline.

## Write a recipe

Start from [`recipes/books.yaml`](recipes/books.yaml) or [`recipes/places.yaml`](recipes/places.yaml), and use `preview` until the fields look right.

| Setting | Needed | What it says |
| --- | :---: | --- |
| `name` | yes | What the recipe is called |
| `find` | yes | What you're looking for, in a sentence |
| `sources` | yes | Pages that list it |
| `fields` | yes | What to take from each record. One must be `name` or `title`. The link is always included, as `url`. |
| `need` | | Fields a record can't do without |
| `until` | | A date field. Once it has passed, the record leaves the list. |
| `skip` | | Unwanted things that appear in the same lists. Turns on sorting by meaning, and votes. |
| `same` | | Fields that together mean two records are the same thing, such as `[name, city]` |
| `new_per_run` | | Stop after about this many new records |
| `timezone` | | For sites that give times without one, such as `Asia/Kolkata` |
| `robots` | | `follow` (default) or `ignore` |

A field is a sentence, or a few settings:

```yaml
fields:
  name: What is being offered
  saving: {is: How much is taken off, also: [discount, you save]}    # other names sites use for it
  price: {is: What it costs, type: money, not: [shipping]}           # names that are never it
  level: {is: Who it is for, one_of: [student, teacher]}
  ends: {is: The last day to claim it, type: date}
```

Types are `text`, `number`, `money`, `date`, `time`, `link`, `yes_no` and `list`.

> [!TIP]
> If a field stays empty, add the site's own word for it to `also`. Descriptions alone match many names, but not all. Put quotes around a sentence that contains a comma.

## Use it from Python

```python
from orbweaver import Orbweaver

with Orbweaver("recipes/books.yaml") as orb:
    print(orb.preview()["records"])      # try it, nothing is saved
    orb.run(new=30)                      # learn the sources, then collect
    for book in orb.records():
        print(book["title"], book["price"], book["url"])
    print(orb.held())                    # what was kept off the list, and why
```

A recipe can also be passed as YAML text or a dict, so your program can build one itself.

| Call | What you get |
| --- | --- |
| `preview(source=None, limit=5)` | What one source gives, how full each field is, and how the site was read. Saves nothing and needs no database. |
| `run(new=None, relearn=False)` | Learns new sources and collects. Returns the counts, and any source that gave nothing. |
| `records(limit=None, offset=0)` | Your records as a list of dicts, newest first |
| `csv()` | The same, as CSV text |
| `held()` | What was kept off the list, by reason |
| `vote(up=[...], down=[...])` | Links that belong and links that don't. Needs `skip` in the recipe. |

A recipe with mistakes raises `RecipeError`, and its `problems` list names all of them. The `orbweaver` command offers the same calls.

## How it works

```mermaid
flowchart TD
    A([Your recipe]) --> B[Learn each source: find its list and its next page]
    B --> C[Read each record, and its own page for what the list leaves out]
    C --> D{Wanted, and complete enough?}
    D -- yes --> E[Merge repeats] --> F([Records: Python, JSON, CSV])
    D -- no --> G[Held back, with the reason]
```

Held records are judged again after each run, so a fact that turns up later can let them in.

**What it can't do yet:** read pages behind a login, PDFs or images. A record that disappears from its site stays in your list unless `until` ends it.

## Bigger setups

A recipe is a short form of the engine's **profile**, which has many more settings. These profiles power the [Brabble](https://brabble.ai) directory and are good examples of what it can grow into:

| Profile | Looks for | Sources listed |
| --- | --- | ---: |
| [`public_events`](profiles/public_events.yaml) | 50 kinds of startup, tech, professional and student events | 152 |
| [`hackathons`](profiles/hackathons.yaml) | Hackathons, with deadlines, rounds and prizes | 50 |
| [`competitions`](profiles/competitions.yaml) | Student competitions and quizzes | 7 |
| [`jobs`](profiles/jobs.yaml) | Job postings (early) | 2 |

```bash
discover learn   --profile public_events https://luma.com/bengaluru
discover harvest --profile public_events --new 20
discover export  --profile public_events --format ics --out events.ics
```

`discover --help` lists the rest, and the [engine docs](docs/discovery-engine.md) cover every setting.

<details>
<summary><b>How accurate is the sorting?</b></summary>

<br>

Measured on the events profile, with 557 hand-labelled events, each judged by a version that hadn't seen its label:

| | Result |
| --- | ---: |
| Right overall | 94% |
| Wanted events kept | 179 of 194 |
| Unwanted events let in | 18 of 363 |

The yes-or-no answer is more reliable than the exact kind: an AI meetup may be filed under "AI Learning Sessions".

A new recipe starts with only your descriptions, so expect less until you have voted on some records.

</details>

<details>
<summary><b>Settings</b></summary>

<br>

| Setting | Default | What it does |
| --- | --- | --- |
| `AGENT_NAME` | none, required | The name the crawler gives to sites. Names of well-known bots are refused. |
| `DISCOVER_DATABASE_URL` | `postgresql:///brabble_discover` | Where records are kept. Set it in the shell. |
| `DISCOVER_BROWSERS` | half the cores, 1 to 3 | Browsers open at once for `discover`. `orbweaver` uses one. |
| `DISCOVER_DB_SAVERS` | 8 | Connections used for saving |

</details>

<details>
<summary><b>Project map</b></summary>

<br>

```text
src/orbweaver/         what you use
  recipe.py            the YAML format
  core.py              the Python interface
  cli.py               the orbweaver command
src/brabble/engine/    what does the work
  crawler.py           how pages are read: requests, shared browsers, page cache
  learn.py             works out how a site serves its list
  records.py           finds repeated records and what each column means
  sites.py             collects from every learned site
  kinds.py             sorts by meaning, learns from votes
  match.py             decides when two records are one thing
  admit.py             decides what may be listed
  runs.py              resumes a run that was cut off
recipes/               short recipes to start from
profiles/              full engine profiles
tests/                 offline tests on saved pages
```

The engine lives in a package named `brabble`, after the directory it was built for.

</details>

## Tests

```bash
python -m pytest
```

The tests use saved pages and start their own private PostgreSQL, so your data isn't touched. The sentence model is downloaded first if it's missing.

## Crawl responsibly

- **You choose the sites.** Check each site's terms before you crawl it, and before you republish what you collect.
- **Recipes follow `robots.txt`.** The profiles in `profiles/` don't: set `crawl.respect_robots: true` in one before running it on a server or a schedule.
- **It uses its own name**, and learning and collecting send one request at a time to each site.
- **Pages can contain personal details.** Collected data is kept out of git. Keep it private.
- **Sites make mistakes.** Confirm prices, dates and terms at the source before relying on them.

## Credits

The `robots.txt` parser and the older collectors’ event reader come from [Mapsee](https://github.com/tophe112-source/mapsee-aggregator) (MIT). Matching and sorting use [bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5), and dates are read with [spaCy](https://spacy.io).
