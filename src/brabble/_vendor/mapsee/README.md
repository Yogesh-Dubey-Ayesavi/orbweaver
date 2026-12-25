# Vendored Mapsee modules

Copied from https://github.com/tophe112-source/mapsee-aggregator (MIT, see LICENSE). One copy replaces five identical ones that were scattered across the project.

Local change: `robots_txt.Robots.__init__` takes a `token` argument and `check()` uses it, so callers match robots.txt groups under their own crawler name instead of the hard-wired `mapseeaggregator`.
