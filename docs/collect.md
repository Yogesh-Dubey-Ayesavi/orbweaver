# Personal opportunity collector

This local Python 3.12 trial uses no account, platform API, API key, GPU or trained model. It processes a folder when you run it. No schedule is installed.

## Try the examples on macOS

Open Terminal inside the extracted folder.

    python3 -m venv .venv
    source .venv/bin/activate
    python -m pip install -r requirements.txt
    python collect.py example.eml examples.jsonl feed.xml --out demo.json

The email and RSS feed are fictional. The JSON Lines examples paraphrase three announcements. Look in demo.json for six candidates, including one with separate start, idea, submission and results dates.

## Find leads

Use https://www.google.com/alerts to request email for each query you find useful. Try these individually.

    site:linkedin.com/posts "hackathon" "register"
    site:x.com "hackathon" "prize pool"
    site:ac.in "hackathon" "registration"
    "online hackathon" "submissions due"

Search indexes have gaps. Use X's own search manually too. Save individual allowed announcements as text, one per file. A first line containing only the source URL is optional. For alerts, save the original email as .eml. The email parser uses simple layout rules. Plain text email is treated as one lead. With HTML digests check that each snippet matches the right link. You can also supply local RSS or Atom XML, saved HTML, or JSON Lines with source, title and text.

Put these files in inbox and run the following.

    python collect.py

This rebuilds candidates.json from that folder. It collapses identical outputs in that run. Review each candidate with the organizer. Snippets are incomplete and relative dates, negations and multiple rounds can be misinterpreted. Use a dedicated folder for opportunity notices only. Saved links and text can contain personal details or tracking codes. Keep the output private.

## Sites with no feed

For an organizer that permits direct crawling, provide its public HTTPS event page explicitly. Use --page again for another page. Alert links are never followed automatically.

    python collect.py --page https://dev.to/challenges/sentry-2026-12-02 --out checked.json

The reader checks robots.txt with Mapsee's parser and skips redirects, non-HTML responses and blocked sites. It reads server HTML only. No automated LinkedIn or X requests are made. Check source terms independently. The bundled robots_txt.py and LICENSE are from https://github.com/tophe112-source/mapsee-aggregator.
