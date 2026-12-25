# Brabble remote hackathon trial

Open remote_hackathons.html to filter the December 19, 2026 snapshot. The same 19 records are in remote_hackathons.json. A missing registration cutoff means it could not be established. The submission deadline does not guarantee that registration is still possible. Prize details are organizer claims. Check the linked rules before publishing.

## Run the deterministic extraction again

From this folder using Python 3.12 on macOS or Linux, run

    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install -r requirements.txt
    python remote.py

This refreshes raw_candidates.json only. It uses 10 public Unstop pages in unstop.json and one Eventbrite listing. It checks crawl rules, parses labelled HTML fields and examines Mapsee JSON-LD before the original map-based filter discards virtual events. It calls no AI model. Four Unstop listings with hybrid or offline rounds went to review. Always check reward fragments, audience, deadlines and every round before publishing. A format match does not test whether an event is still open.

The 19 enriched records combine the seven candidates with manual source checks, including 12 additional Devpost listings checked through public search, rules and schedule pages. All 17 direct requests to Devpost were denied with HTTP 403. This script does not retry those pages. Two expired or expiring listings, two with conflicting dates and one with an in-person finale were left out of the Devpost selections. A new crawl will not rebuild the enriched file.

The upstream Python modules and LICENSE are a subset of https://github.com/tophe112-source/mapsee-aggregator under MIT. The additional remote.py script is specific to these trial inputs. The parser skips unrecognized markup. No user credentials or database are required.
