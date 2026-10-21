"""Thin Datadog and Dash0 HTTP clients."""
import os
import time

import requests


class Datadog:
    def __init__(self, site=None, api_key=None, app_key=None):
        site = site or os.environ.get("DD_SITE", "datadoghq.com")
        self.base = f"https://api.{site}"
        self.h = {"DD-API-KEY": api_key or os.environ["DD_API_KEY"],
                  "DD-APPLICATION-KEY": app_key or os.environ["DD_APP_KEY"]}

    def _get(self, path, **params):
        for attempt in range(5):
            r = requests.get(self.base + path, headers=self.h, params=params, timeout=60)
            if r.status_code == 429:
                time.sleep(int(r.headers.get("X-RateLimit-Reset", "5")) + 1)
                continue
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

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

    def metric_metadata(self, name):
        try:
            return self._get(f"/api/v1/metrics/{name}")
        except requests.HTTPError:
            return {}


class Dash0:
    def __init__(self, api_url=None, token=None, dataset=None):
        self.base = (api_url or os.environ["DASH0_API_URL"]).rstrip("/")
        self.h = {"Authorization": f"Bearer {token or os.environ['DASH0_AUTH_TOKEN']}"}
        self.dataset = dataset or os.environ.get("DASH0_DATASET", "default")

    def query(self, promql, window_s=3600):
        """Instant query; returns (ok, n_series, error)."""
        r = requests.post(f"{self.base}/api/prometheus/api/v1/query", headers=self.h, timeout=60,
                          data={"query": promql, "dataset": self.dataset})
        try:
            body = r.json()
        except ValueError:
            return False, 0, f"HTTP {r.status_code}"
        if body.get("status") != "success":
            return False, 0, body.get("error") or body.get("message") or f"HTTP {r.status_code}"
        return True, len(body["data"]["result"]), None
