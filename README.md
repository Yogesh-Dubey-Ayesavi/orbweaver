<p align="center">
  <img src="docs/assets/banner.svg" alt="Orbweaver. Give it web pages that list things. Get back structured records." width="100%">
</p>

<p align="center">
  <img src="https://img.shields.io/badge/python-3.12_to_3.14-F2B441?style=flat-square&labelColor=16213A" alt="Python 3.12 to 3.14">
  <img src="https://img.shields.io/badge/storage-SQLite_or_PostgreSQL-5CC8B0?style=flat-square&labelColor=16213A" alt="Storage: SQLite or PostgreSQL">
  <img src="https://img.shields.io/badge/use_it_from-Python_or_the_terminal-F26B5E?style=flat-square&labelColor=16213A" alt="Use it from Python or the terminal">
  <img src="https://img.shields.io/badge/LLM_calls-none-AFC0E6?style=flat-square&labelColor=16213A" alt="No LLM calls">
</p>

**Orbweaver is a Python crawler that turns web pages listing things (products, places, offers, events) into structured records.** You write a short YAML file that names the pages and describes the fields you want. Orbweaver finds the list on each page, follows it through all its pages, opens each item for missing details, and saves the results in a single file. When something comes out wrong, you correct a few records and it [learns from them](#training-it-with-your-corrections).

You don't write CSS selectors or a parser for each site. For example, this file is all it needs to collect the title, price and stock of 1,000 books from an online shop:

```yaml
name: books
find: Books for sale with their price.
sources:
  - https://books.toscrape.com/
schema:
  type: object
  required: [title, price]
  properties:
    title: {type: string, description: The title of the book}
    price: {type: string, format: money, description: What it costs}
    stock: {type: string, description: Whether it can be bought now}
```

`schema` is standard [JSON Schema](https://json-schema.org), the same language OpenAPI uses. If you already have an OpenAPI file, you can [point to it](#using-an-openapi-file).

Each book comes back like this:

```json
{
  "title": "A Light in the Attic",
  "price": "GBP 51.77",
  "stock": "In stock (22 available)",
  "url": "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html"
}
```

## Contents

- [What it can and can't collect](#what-it-can-and-cant-collect)
- [Install](#install)
- [Walk-through: your first crawl](#walk-through-your-first-crawl)
- [How it works](#how-it-works)
- [Recipe reference](#recipe-reference)
- [Training it with your corrections](#training-it-with-your-corrections)
- [Python reference](#python-reference)
- [Command reference](#command-reference)
- [Where records are saved](#where-records-are-saved)
- [Using a proxy](#using-a-proxy)
- [Questions and problems](#questions-and-problems)
- [Large crawls: engine profiles](#large-crawls-engine-profiles)
- [Development](#development)
- [Before you crawl a site](#before-you-crawl-a-site)

## What it can and can't collect

It works on pages that show **three or more similar items**, each with a name and usually a link: a shop category, a directory of places, an events calendar, a page of deals.

| It can read | It can't read |
| --- | --- |
| Lists written in the page's HTML | Pages behind a login |
| Lists loaded by JavaScript or a data call | PDFs, and text inside images |
| Lists spread over numbered or "next" pages | A single article or a page with no repeated items |
| Extra facts on each item's own page | Sites that block crawlers |

## Install

You need Python 3.12, 3.13 or 3.14. There is no database server to install.

**1. Get the code and its packages**

```bash
git clone https://github.com/Yogesh-Dubey-Ayesavi/orbweaver.git
cd orbweaver
python3.13 -m venv .venv
source .venv/bin/activate
python -m pip install -e .
```

**2. Install the browser** it uses to open pages drawn by JavaScript

```bash
playwright install chromium
```

**3. Name your crawler.** Sites see this name with every request.

```bash
cp .env.example .env
```

Open `.env` and set `AGENT_NAME`, for example `AGENT_NAME=AcmeReader`. Names of well-known bots such as Googlebot are refused.

The first crawl also downloads a 67 MB language model, once. It runs on your own machine.

## Walk-through: your first crawl

This uses [`recipes/books.yaml`](recipes/books.yaml), which reads a practice shop made for testing crawlers.

### Step 1. Preview

`preview` reads the first page of one source and shows what it found. It saves nothing, so use it while you write a recipe.

```bash
orbweaver preview recipes/books.yaml --limit 1
```

```json
{
  "source": "https://books.toscrape.com/",
  "status": "learned",
  "reason": null,
  "found": 20,
  "records": [
    {
      "stock": "In stock (22 available)",
      "reviews": 0,
      "price": "GBP 51.77",
      "url": "https://books.toscrape.com/catalogue/a-light-in-the-attic_1000/index.html",
      "title": "A Light in the Attic"
    }
  ],
  "filled": {"title": 1.0, "price": 1.0, "stock": 1.0, "reviews": 1.0},
  "sorted_by_meaning": false
}
```

- `found` is how many items are on the first page.
- `filled` is the share of the shown records that have each field. `1.0` means all of them; `0.0` means the field was never found, and [here is how to fix that](#a-field-is-always-empty).

### Step 2. Run

`run` goes through every page and saves the records. `--new 30` stops after about 30 new ones.

```bash
orbweaver run recipes/books.yaml --new 30
```

<p align="center">
  <img src="docs/assets/terminal.svg" alt="The run learns the shop in 25 seconds, finds 1000 books and reads 30 in full; records then shows one book" width="92%">
</p>

In this run Orbweaver took 25 seconds to learn the site, found all 1,000 books, and saved 30. Run the same command again and it skips the learning, continues with the next 30, and doesn't save anything twice.

### Step 3. Use the records

```bash
orbweaver records recipes/books.yaml --format csv > books.csv
```

Or from your own program:

```python
from orbweaver import Orbweaver

with Orbweaver("recipes/books.yaml") as orb:
    orb.run(new=30)
    for book in orb.records():
        print(book["title"], book["price"], book["url"])
```

### Step 4. Correct what came out wrong

If a value is wrong or missing, you can teach Orbweaver the right one:

```bash
orbweaver snapshot recipes/books.yaml   # writes books.snapshot.yaml: correct it in your editor
orbweaver learn recipes/books.yaml      # learns from your corrections
orbweaver run recipes/books.yaml        # uses what it learned
```

[Training it with your corrections](#training-it-with-your-corrections) shows this with a real example.

## How it works

```mermaid
flowchart TD
    A([Recipe]) --> B[1. Learn the site]
    B --> C[2. Read the list, page by page]
    C --> D[3. Open each item for missing fields]
    D --> E{4. Has every needed field,<br/>and is not on the skip list?}
    E -- yes --> F[5. Merge with the same item seen before] --> G([Saved record])
    E -- no --> H[Held back, with the reason]
```

1. **Learn the site.** The first time it sees a source, Orbweaver downloads the page and also opens it in a browser. It looks for repeated blocks in the HTML, lists inside the page's embedded data, and lists in the data calls the page makes. It picks the one that gives the most records with the most of your fields. Then it works out how to get the next page and remembers all of this.
2. **Read the list.** Later runs use what was learned, usually without a browser. If the site has changed and the list is no longer there, it learns the site again.
3. **Match your fields.** Each column on the site is compared with your property names and the names under `x-also-called`. What's left is compared with your description by meaning, so a column called "opening times" can fill a field described as "When it is open". If no field is clearly the closest, the value is left out.
4. **Open each item.** If the list doesn't show all your fields, the item's own page is read for the rest.
5. **Check.** A record without a property listed in `required`, or closer in meaning to something in `skip` than to `find`, is held back. You can see held records and the reasons.
6. **Merge and save.** Two records with the same link become one. Each record is saved as soon as it's read, so a crash loses at most the items being read at that moment. Start the run again within 12 hours and it continues where it stopped.

On later runs, an item is read again only when its entry in the list has changed or seven days have passed.

## Recipe reference

A recipe is one YAML file. This one uses most of the settings:

```yaml
name: student-offers
find: Discounts and free plans on software that students can claim.
skip:
  - A job opening at a company
  - A news article or blog post
sources:
  - https://example.com/student-deals
  - https://example.org/offers
schema:
  type: object
  required: [name, discount]
  properties:
    name:
      type: string
      description: What is being offered
    discount:
      type: string
      description: How much is taken off the price
      x-also-called: [saving, you save]
    price:
      type: string
      format: money
      description: What it costs after the discount
      x-not: [shipping]
    level:
      type: string
      enum: [student, teacher]
      description: Who can claim it
    ends:
      type: string
      format: date
      description: The last day to claim it
until: ends
```

### Settings

| Setting | Required | Meaning |
| --- | :---: | --- |
| `name` | yes | A short id: small letters, digits, `-` and `_`. Records are stored under it, so changing it starts a new collection. |
| `find` | yes | One sentence saying what you want. Used together with `skip` to sort out unwanted items. |
| `sources` | yes | Addresses of the pages that show the list. |
| `schema` | yes | What one record looks like; see [The schema](#the-schema). |
| `skip` | no | Sentences describing unwanted items that appear in the same lists. |
| `until` | no | A property with format `date` or `date-time`. Once that day has passed, the record is no longer returned. |
| `same` | no | Properties that identify an item, such as `[name, city]`. Records that agree on all of them are merged, even if their links differ. |
| `new_per_run` | no | Stop each run after about this many new records. `0`, the default, means no limit. |
| `timezone` | no | For sites that give times without a time zone, for example `Asia/Kolkata`. |
| `proxy` | no | Send every request through this proxy; see [Using a proxy](#using-a-proxy). |
| `no_proxy` | no | A list of hosts to reach without the proxy. |
| `robots` | no | `follow` (default) obeys each site's `robots.txt`. `ignore` doesn't. |

### The schema

It is [JSON Schema](https://json-schema.org/draft/2020-12), draft 2020-12. OpenAPI 3.1 uses the same one. Three rules apply here:

- One property must be called `name` or `title`.
- A record is flat: no objects inside it. The item's link is always added as `url`.
- A record without everything in `required` is held back instead of returned.

| Keyword | What Orbweaver does with it |
| --- | --- |
| `description` | Finds the value on the page by its meaning, so write a clear sentence. |
| `type` | `string`, `number`, `integer`, `boolean`, or `array` with `items: {type: string}`. |
| `format` | `date` (`2027-01-30`), `date-time` (`2027-01-30T08:30:00+00:00`), `uri`, or `money` (`GBP 51.77`). |
| `enum` | Accepts only these values. |
| `pattern`, `minLength`, `minimum` and similar | Checked as usual. A value that doesn't fit is dropped. |

JSON Schema leaves names that start with `x-` free for extra information. Orbweaver has two:

| Extra | Meaning |
| --- | --- |
| `x-also-called` | Other names sites use for this property. The surest way to get it filled. |
| `x-not` | Words in a site's own name for a value that rule it out. `x-not: [shipping]` keeps the shipping price out of `price`. |

`money` isn't one of the formats JSON Schema defines. Other tools simply treat it as text.

If a sentence contains a comma and you use `{ }`, put it in quotes: `{type: string, description: "Its size, weight and colour"}`.

### Using an OpenAPI file

Point `schema` to a schema you already have, in a YAML or JSON file next to the recipe:

```yaml
schema:
  $ref: openapi.yaml#/components/schemas/Offer
```

### Help from your editor

Put this on the first line of a recipe. Editors with YAML language support, such as VS Code with the YAML extension, then complete the settings and underline mistakes:

```yaml
# yaml-language-server: $schema=../src/orbweaver/recipe.schema.json
```

## Training it with your corrections

A recipe starts with only your descriptions to go by. To improve it, correct some records by hand. Orbweaver learns from them and applies that to every record. Training runs on your own machine, usually with a few examples, and no LLM is involved.

### What it can learn

| You correct | It learns | Examples needed |
| --- | --- | --- |
| A value that is wrong or missing | Where on the site the right value stands. It reads that place from then on. | 1 works; 3 or more is safer |
| A property with `enum`, such as fiction or nonfiction | Which choice fits, by comparing the meaning of a record with your examples | At least 3 each for two or more choices; often more |
| A record you didn't ask for | To hold back records like it, even if the recipe has no `skip` | 1 or more |

### An example

This recipe asks the practice shop for two things it has trouble with. The shop labels its code "UPC", which the description doesn't mention, and it never says whether a book is fiction.

```yaml
name: books
find: Books for sale with their price.
sources: [https://books.toscrape.com/]
schema:
  type: object
  required: [title]
  properties:
    title: {type: string, description: The title of the book}
    price: {type: string, format: money, description: What it costs}
    code: {type: string, description: The number the shop files it under}
    mood: {type: string, enum: [fiction, nonfiction], description: Whether the story is made up}
```

**1. Take a snapshot.** After `orbweaver run books.yaml --new 30`, both properties are empty. This writes the saved records to `books.snapshot.yaml`, next to the recipe:

```bash
orbweaver snapshot books.yaml
```

```yaml
- url: https://books.toscrape.com/catalogue/wall-and-piece_971/index.html
  wanted: true
  title: Wall and Piece
  price: GBP 44.18
  code: null
  mood: null
```

**2. Correct it** in any editor:

```yaml
- url: https://books.toscrape.com/catalogue/wall-and-piece_971/index.html
  wanted: true
  title: Wall and Piece
  price: GBP 44.18
  code: ccd9ffa25efabdea
  mood: nonfiction
```

| What is wrong | What to write |
| --- | --- |
| A value is wrong or missing | The right value |
| A value shouldn't be there | `null` |
| The record isn't what you asked for | `wanted: false` |

Anything you leave as it is counts as right. **Delete the records, or single lines, that you didn't check.** Otherwise it learns that an empty value was correct.

**3. Learn.**

```bash
orbweaver learn books.yaml
```

We corrected `code` on 4 books and `mood` on 18. This is the main part of what it printed:

```json
"code": {
  "checked": 4,
  "right_before": 0,
  "right_after": 4,
  "note": "now read from 'upc' on the record's page"
},
"mood": {
  "checked": 18,
  "right_before": 0,
  "right_after": 0,
  "note": "not learned: only 13 of 18 examples could be told from the others; more examples may help"
}
```

**4. Run again.** The next run reads the saved records again from the new place. All 35 books then had a code, from 4 corrections.

### How to read the result

`right_after` is a test, not a promise. Each of your examples is judged using only the others, so it estimates how well unseen records will do.

An `enum` is learned only if at least 80% of the examples pass that test. Above, 13 of 18 (72%) wasn't enough, so Orbweaver kept the 18 answers we gave and left the other books empty instead of guessing. In another trial with 24 examples, 20 passed (83%) and `mood` was learned. It had little more than the title to go on there. Properties that say more about an item, such as a description, give it more to compare.

### Good to know

- **Repeat it** whenever you see new mistakes. Each round adds to what was learned before. `snapshot` won't overwrite corrections you haven't learned from yet.
- **What was learned** is in `books.learned.json`. Keep it in version control with the recipe, and anyone who has both files starts from the trained version. Delete it to forget everything.
- **Your own corrections stand.** A corrected value is replaced only if the site later shows something new.
- **You can train before the first run.** Write a file of examples in the same form as a snapshot and use `orbweaver learn books.yaml --file examples.yaml`.
- **From Python**, call `orb.snapshot()` and, once the file is corrected, `orb.learn()`.

## Python reference

```python
Orbweaver(recipe, database=None, proxy=None, no_proxy=None)
```

`recipe` is a path to a YAML file, YAML text, or a dict, so a program can build recipes itself. `database` says where records are saved; see [Where records are saved](#where-records-are-saved). `proxy` and `no_proxy` are explained under [Using a proxy](#using-a-proxy).

| Method | What it does | What it returns |
| --- | --- | --- |
| `preview(source=None, limit=5)` | Reads the first page of one source. Saves nothing and needs no database. | A dict with `status`, `found`, `records`, `filled`, and `steps` (how the site was read) |
| `run(new=None, relearn=False)` | Learns new sources and collects from all of them. `relearn=True` studies every site again. | Counts: `new`, `listed`, `held_back`, `seconds`, and `problems` (sources that gave nothing, and why) |
| `records(limit=None, offset=0, include_expired=False)` | Reads the saved records, newest first. | A list of dicts with your fields and `url`, `id`, `status`, `updated_at`, `sources` |
| `csv()` | The saved records as CSV. | Text |
| `held()` | Shows what was held back. | A list such as `[{"why": "no price", "count": 3, "examples": [...]}]` |
| `snapshot(path=None, limit=50)` | Writes saved records to a YAML file for you to correct. | The file's path |
| `learn(path=None)` | Learns from the corrected file; see [Training it with your corrections](#training-it-with-your-corrections). | For each property: how many were `checked` and `corrected`, and how many were right before and after |

A mistake in the recipe raises `RecipeError`. Its `problems` list names every mistake at once. A proxy that can't be used raises `ProxyError`.

## Command reference

| Command | What it does |
| --- | --- |
| `orbweaver check FILE` | Checks the recipe without using the network |
| `orbweaver preview FILE` | Shows what one source gives. `--source URL` tries another page; `--steps` shows how it was read. |
| `orbweaver run FILE` | Collects. `--new N` limits new records; `--relearn` studies the sites again. |
| `orbweaver records FILE` | Prints the records. `--format csv`, `--limit N`, `--expired` |
| `orbweaver held FILE` | Prints what was held back, and why |
| `orbweaver snapshot FILE` | Writes records to a file for you to correct. `--limit N`, `--file PATH` |
| `orbweaver learn FILE` | Learns from the corrected file. `--file PATH` |

`preview`, `run` and `learn` also take `--proxy ADDRESS` and `--no-proxy HOSTS`.

## Where records are saved

In one SQLite file, `orbweaver.db`, next to your recipe. It is made on the first run and holds the records, what was learned about each site, and the place to continue from after a crash. All recipes in the same folder share it. To start over, delete it.

To keep it somewhere else:

```bash
orbweaver --database ~/crawls/books.db run recipes/books.yaml
```

```python
Orbweaver("recipes/books.yaml", database="crawls/books.db")
```

**PostgreSQL** is optional. Use it when several machines share the records, or when your app already reads from one:

```bash
python -m pip install -e ".[postgres]"
export DISCOVER_DATABASE_URL=postgresql://user@host/mydb      # or put it in .env
```

Everything works the same on both. Records aren't copied from one to the other when you switch.

## Using a proxy

You choose the proxy when you run Orbweaver, not when you install it. Two runs can use two different proxies.

**For one run**, name it in the command:

```bash
orbweaver run recipes/books.yaml --proxy http://proxy.example.com:8080
```

**From Python**, pass it in. You can also change it later; the next `preview()` or `run()` uses the new one:

```python
orb = Orbweaver("recipes/books.yaml", proxy="http://proxy.example.com:8080")
orb.run(new=30)

orb.proxy = "socks5://other.example.com:1080"
orb.run(new=30)
```

**For every run**, set it in the environment or in `.env`. This is the best place for a proxy with a password:

```bash
ORBWEAVER_PROXY=http://name:password@proxy.example.com:8080
```

**For one recipe**, write it in the recipe. Use `${...}` to take the address from the environment, so the password isn't in the file:

```yaml
proxy: ${SHOP_PROXY}
no_proxy: [intranet.example.com]
```

### Which setting wins

The first one that is set:

1. `--proxy`, or `proxy=` in Python
2. `proxy:` in the recipe
3. `ORBWEAVER_PROXY`
4. The usual `HTTPS_PROXY`, `ALL_PROXY`, then `HTTP_PROXY`. Whichever is found first is used for all requests, both `http://` and `https://`.

To use no proxy even though a later one is set, write `none`, or `proxy=False` in Python. The proxy in your macOS or Windows system settings isn't used.

### What goes through it

| Request | Through the proxy |
| --- | :---: |
| Pages, data calls and redirects | yes |
| `robots.txt` | yes |
| The browser, with everything a page loads in it | yes |
| The language model's download on the first crawl | yes |
| The connection to PostgreSQL, if you use it | no |
| `pip install` and `playwright install` | no; set `HTTPS_PROXY` while you run those |

### Addresses it accepts

| Address | Notes |
| --- | --- |
| `http://host:8080` | The usual kind. It carries `https://` sites too. |
| `http://name:password@host:8080` | In a password, write `@` as `%40`, `:` as `%3A` and `/` as `%2F`. |
| `https://host:443` | Only if the connection to the proxy itself is encrypted. |
| `socks5://host:1080` | The proxy also looks up the site names. The browser can't log in to a SOCKS proxy, so with a name and password you need `Orbweaver(..., browser=False)`. |

Hosts to reach directly go in `--no-proxy a.com,b.com`, `no_proxy`, `ORBWEAVER_NO_PROXY` or `NO_PROXY`. Each covers its subdomains.

### If the proxy doesn't work

The proxy is tried before any site is read. If it doesn't answer or refuses the login, the run stops with a `ProxyError`. If it fails during a run, those requests fail; they are never sent directly instead. Passwords are left out of error messages and aren't saved with your records.

## Questions and problems

### A field is always empty

Open the page and see what the site calls it. Add that word to `x-also-called`, then preview again:

```yaml
stock: {type: string, description: Whether it can be bought now, x-also-called: [availability]}
```

Matching by description alone is deliberately careful. In a test on 40 column names from different kinds of site, it recognised 19 and got one wrong, so expect to use `x-also-called` for some fields.

If you don't know what the site calls it, write the right value on a few records and let Orbweaver [find where it stands](#training-it-with-your-corrections).

### The preview says `empty`, `blocked` or `failed`

- `empty`: no repeated list with your fields was found. Check that the address leads to the list itself, not to a home page. `--steps` shows what was tried.
- `blocked`: the site refused the request, or its `robots.txt` disallows it.
- `failed`: the page couldn't be opened. `reason` says why.

### Records I don't want are collected

Describe them under `skip`. If some still get through, set `wanted: false` on a few of them in a snapshot and run `learn`; see [Training it with your corrections](#training-it-with-your-corrections). Similar ones are then judged the same way.

<details>
<summary>How accurate is this sorting?</summary>

<br>

It was measured on our events profile with 557 hand-labelled events, each judged by a version that hadn't seen its label:

| | Result |
| --- | ---: |
| Right overall | 94% |
| Wanted events kept | 179 of 194 |
| Unwanted events let in | 18 of 363 |

A new recipe has only your descriptions to go by, so expect lower accuracy until you have corrected some records.

</details>

### An item was removed from the site but is still in my records

Orbweaver doesn't remove items that disappear from a site. Only a passed `until` date ends a record.

### Does it send my data to an AI service?

No. The matching model runs on your machine, and there are no calls to a language model service.

### It uses too much memory

`orbweaver` opens one browser, which takes a few hundred MB. The `discover` command below opens up to three; use `--browsers 1` to limit it.

## Large crawls: engine profiles

A recipe is a short form of an **engine profile**. Profiles have more settings, such as rules for merging near-identical records, schema.org types, schedules and several workers. They are run with a second command, `discover`.

The profiles here are the ones that fill the [Brabble](https://brabble.ai) directory:

| Profile | Collects | Sources |
| --- | --- | ---: |
| [`public_events`](profiles/public_events.yaml) | 50 kinds of startup, tech, professional and student events | 152 |
| [`hackathons`](profiles/hackathons.yaml) | Hackathons, with deadlines, rounds and prizes | 50 |
| [`competitions`](profiles/competitions.yaml) | Student competitions and quizzes | 7 |
| [`jobs`](profiles/jobs.yaml) | Job postings; an early version | 2 |

```bash
discover learn   --profile public_events https://luma.com/bengaluru    # study one site
discover harvest --profile public_events --new 20                      # collect about 20 new events
discover export  --profile public_events --format csv --out events.csv
```

Every setting is explained in the [engine documentation](docs/discovery-engine.md).

## Development

```bash
python -m pytest
```

The tests run on saved pages and temporary databases, so they never touch your data. They use SQLite; run them with `ORBWEAVER_TEST_DB=postgres` to use a temporary PostgreSQL server instead.

```text
src/orbweaver/         the part you use
  recipe.py            reads and checks a recipe
  core.py              the Orbweaver class
  lessons.py           what your corrections teach
  trace.py             finds where a corrected value stands on a site
  cli.py               the orbweaver command
src/brabble/engine/    the engine underneath
  proxy.py             decides which way requests go out
  crawler.py           downloads pages and shares the browsers
  learn.py             works out how a site shows its list
  records.py           finds repeated items and matches columns to fields
  sites.py             collects from every learned site
  kinds.py             sorts wanted from unwanted by meaning
  match.py             decides when two records are the same item
  admit.py             decides which records are held back
  runs.py              continues a run that was cut off
  saved.py             reads announcements you saved as files
recipes/               example recipes
profiles/              engine profiles
docs/                  engine documentation
tests/                 tests and the saved pages they read
```

The repository holds only the crawler. Git ignores the `.db` files with your records, exported `.csv` files in `data/`, the downloaded model in `models/`, and anything you put in `archive/`.

The engine's package is called `brabble` because it was first built for the Brabble directory.

## Before you crawl a site

- Read the site's terms, both for crawling it and for republishing what you collect.
- Recipes obey `robots.txt` unless you set `robots: ignore`. The engine profiles **don't** check it by default; set `crawl.respect_robots: true` in a profile to change that.
- Pages can contain names, emails and phone numbers. Keep collected data private.
- Check prices, dates and terms at the source before you rely on them.

## Credits

- [Mapsee](https://github.com/tophe112-source/mapsee-aggregator) (MIT): the `robots.txt` parser
- [bge-small-en-v1.5](https://huggingface.co/BAAI/bge-small-en-v1.5): the model that compares meanings
- [spaCy](https://spacy.io): reading dates in sentences
