"""Page fetcher built on curl_cffi (no robots.txt check; for local personal use)."""
import hashlib
import time

from curl_cffi import requests

from ..config import agent_name, product_token

IMPERSONATE = "chrome"


class PoliteFetcher:
    def __init__(self, name=None, min_delay=2.0, timeout=17):
        self.name = name or agent_name()
        self.token = product_token(self.name)
        self.min_delay = min_delay
        self.timeout = timeout
        self.headers = {
            "User-Agent": f"{self.name}/1.0 (personal event reader)",
            "Accept": "text/html,text/plain",
        }

    def _session(self):
        s = requests.Session(impersonate=IMPERSONATE)
        s.headers.update(self.headers)
        return s

    def fetch(self, url: str) -> dict:
        """Fetch `url`. Returns a result row.

        Page bytes are under `row["_body"]` only when a 200 came back; the
        caller decides whether to keep them.
        """
        row = {"url": url}
        try:
            session = self._session()
            time.sleep(self.min_delay)
            t0 = time.monotonic()
            r = session.get(url, allow_redirects=False, timeout=self.timeout)
            row.update(
                status=r.status_code,
                elapsed=round(time.monotonic() - t0, 3),
                size=len(r.content),
                sha256=hashlib.sha256(r.content).hexdigest(),
            )
            if r.status_code == 200:
                row["_body"] = r.content
        except Exception as exc:  # noqa: BLE001 - one bad site must not stop the batch
            row["error"] = str(exc)[:180]
        return row
