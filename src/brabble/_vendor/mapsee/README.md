# robots_txt.py, from Mapsee

Copied from https://github.com/tophe112-source/mapsee-aggregator (MIT, see LICENSE). It is the only part of Mapsee in use: it decides whether a site's `robots.txt` allows an address.

Local changes:

- `Robots.__init__` takes a `token` argument and `check()` uses it, so rules are matched under the crawler's own name instead of `mapseeaggregator`.
- `prefetch()` is removed. It was not used, and it opened connections of its own that would have gone around a proxy.
