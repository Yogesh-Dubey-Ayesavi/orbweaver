# Mapsee trial for Brabble

The December 19, 2026 trial tested in-person hackathon pages. The sample folder has results you can inspect immediately. A live rerun will change as pages change or events pass.

## Run on macOS or Linux

Open Terminal in this extracted folder. Tested with Python 3.12.

```sh
python3 -m venv .venv
source .venv/bin/activate
python -m pip install -r requirements.txt
python mapsee_ingest_jsonld.py --config india.json --store india_results.json
```

The last command reads three public event pages. It saved three records in 29.6 seconds in our repeat test. The first run may send a public venue name and city to Photon to find its coordinates. Later runs can use the local cache. The store accumulates records, so use a new output filename for a fresh count. Look for the final unique count and per-site failures. The log's detail-page count excludes URLs given directly in listing.

To rerun the full set and the separate MLH discovery test, use the following commands.

```sh
python mapsee_ingest_jsonld.py --config trial.json --store trial_results.json
python mlh_candidates.py --season 2027
```

## Read the results

- sample/mapsee_trial.csv has the 18 tested inputs and source timings. The original test used five batches with separate stores. Their individual times sum to 81.3 seconds. This excludes installation and manual review. The three-URL rerun is separate.
- 10 records came from 16 detail pages under evaluation. One additional online control and one directory yielded zero. The category comes from the configuration. Mapsee does not independently establish that a page is a hackathon. The review labels in this CSV were added after checking the source pages. Three hybrid listings and two needing review were excluded from the five in-person picks. No registration deadlines or open seats were verified.
- sample/mlh_candidates.csv has 24 directory entries from the first server-rendered page. The additional script uses extruct for Microdata and the card heading for missing names. It uses Mapsee's crawl checks and event type helpers, then writes a separate CSV. It does not visit the organizer links, paginate, or verify attendance. Some events overlap the direct run. Keep the directory timestamps in UTC and verify local schedules with organizers.
- Edit india.json to replace expired pages. Each listing array can contain one or more public event URLs. Use a source you trust and are permitted to fetch. This importer reads Event JSON-LD from the returned HTML. It can also follow a configured link_pattern on a directory, but these sample settings use direct URLs. There is no automatic web-wide discovery or JavaScript rendering.

## Source

The Mapsee modules and LICENSE are from https://github.com/tophe112-source/mapsee-aggregator under MIT. Only the subset used here is bundled. The dependency list is for this trial. The Python file mlh_candidates.py is the additional Brabble trial adapter. No API key, AI service, or database setup is needed. Results stay local.
