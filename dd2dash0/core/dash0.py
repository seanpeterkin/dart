"""Dash0 API client used for validation and comparisons."""
import os

import requests


class Dash0:
    def __init__(self, api_url=None, token=None, dataset=None):
        self.base = (api_url or os.environ["DASH0_API_URL"]).rstrip("/")
        self.h = {"Authorization": f"Bearer {token or os.environ['DASH0_AUTH_TOKEN']}"}
        self.dataset = dataset or os.environ.get("DASH0_DATASET", "default")

    def test_synthetic_check(self, definition):
        """Run a synthetic check definition once without creating it."""
        r = requests.post(f"{self.base}/api/synthetic-checks/test", headers=self.h, timeout=120,
                          json={"dataset": self.dataset, "definition": definition})
        if not r.ok:
            return None, f"HTTP {r.status_code}: {r.text[:300]}"
        return r.json().get("syntheticCheckAttempt", {}), None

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
