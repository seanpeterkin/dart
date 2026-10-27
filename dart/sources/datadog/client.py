"""Datadog API client."""
import os
import sys
import time

import requests

from ...core.model import SourceError

BACKOFF = (1, 2, 4, 8)              # seconds between the 5 attempts
RETRY_STATUS = (500, 502, 503, 504)
MAX_RATE_LIMIT_SLEEP = 300          # a longer X-RateLimit-Reset wait is distrusted: back off instead


class Datadog:
    def __init__(self, site=None, api_key=None, app_key=None, session=None, sleep=time.sleep):
        site = site or os.environ.get("DD_SITE", "datadoghq.com")
        self.base = f"https://api.{site}"
        self.h = {"DD-API-KEY": api_key or os.environ["DD_API_KEY"],
                  "DD-APPLICATION-KEY": app_key or os.environ["DD_APP_KEY"]}
        self.session = session or requests.Session()
        self.sleep = sleep

    def _get(self, path, **params):
        """GET with bounded retries: 429 waits for X-RateLimit-Reset (capped), 5xx backs off exponentially."""
        for attempt in range(len(BACKOFF) + 1):
            r = self.session.get(self.base + path, headers=self.h, params=params, timeout=60)
            if r.status_code != 429 and r.status_code not in RETRY_STATUS:
                r.raise_for_status()
                return r.json()
            if attempt == len(BACKOFF):
                break
            delay = self._delay(r, attempt)
            what = "rate limited" if r.status_code == 429 else f"Datadog {r.status_code}"
            print(f"  {what}, sleeping {delay}s", file=sys.stderr)
            self.sleep(delay)
        raise requests.HTTPError(f"Datadog {r.status_code} on {path} after {attempt + 1} attempts", response=r)

    @staticmethod
    def _delay(r, attempt):
        """Seconds until X-RateLimit-Reset (429 only, at most the cap), else exponential backoff."""
        reset = r.headers.get("X-RateLimit-Reset") if r.status_code == 429 else None
        try:
            delay = max(1, int(reset) + 1)
        except (TypeError, ValueError):
            return BACKOFF[attempt]
        if delay > MAX_RATE_LIMIT_SLEEP:
            print(f"  warning: X-RateLimit-Reset is {delay}s away (over {MAX_RATE_LIMIT_SLEEP}s), not trusted; "
                  "backing off instead", file=sys.stderr)
            return BACKOFF[attempt]
        return delay

    def dashboards(self):
        out, start = [], 0
        while True:
            page = self._get("/api/v1/dashboard", count=100, start=start).get("dashboards", [])
            out.extend(page)
            if len(page) < 100:
                return out
            start += 100

    def dashboard(self, did):
        return self._get(f"/api/v1/dashboard/{did}")

    def monitors(self, tags=None):
        out, page = [], 0
        while True:
            params = {"page": page, "page_size": 100}
            if tags:
                params["monitor_tags"] = tags
            batch = self._get("/api/v1/monitor", **params)
            out.extend(batch)
            if len(batch) < 100:
                return out
            page += 1

    def synthetic_tests(self):
        return self._get("/api/v1/synthetics/tests").get("tests", [])

    def synthetic_test(self, test):
        kind = "api" if test.get("type") == "api" else "browser"
        return self._get(f"/api/v1/synthetics/tests/{kind}/{test['public_id']}")

    def synthetic_results(self, public_id):
        return self._get(f"/api/v1/synthetics/tests/{public_id}/results").get("results", [])

    def metric_metadata(self, name):
        """Metric metadata; {} when Datadog has none (404). Any other failure is an error: without the
        type, counters would be charted as raw values."""
        try:
            return self._get(f"/api/v1/metrics/{name}")
        except requests.HTTPError as e:
            status = e.response.status_code if e.response is not None else None
            if status == 404:
                return {}
            hint = (" (the application key needs the `metrics_read` scope)" if status in (401, 403) else "")
            raise SourceError(f"Datadog returned HTTP {status} for the metadata of metric `{name}`{hint}; "
                              "metric types decide how counters are translated, so the export stops") from None
