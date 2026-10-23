"""End-to-end smoke test: convert the fixture bundle in tests/fixtures/smoke.

No network and no credentials: convert runs without --validate.
Run: python -m unittest discover -s tests -v
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from dd2dash0 import cli

FIXTURE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "smoke")


class SmokeConvertTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", FIXTURE, "--out", cls.out, "--dataset", "ci"])
        with open(os.path.join(cls.out, "migration-report.json")) as f:
            cls.report = json.load(f)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _yaml_files(self, sub):
        d = os.path.join(self.out, sub)
        return sorted(f for f in os.listdir(d) if f.endswith(".yaml"))

    def test_expected_files(self):
        self.assertEqual(self._yaml_files("dashboards"), ["smoke-service-overview.yaml"])
        self.assertEqual(self._yaml_files("check-rules"), ["web-error-logs.yaml", "web-p95-latency-high.yaml"])
        self.assertEqual(self._yaml_files("synthetic-checks"), ["web-health.yaml"])
        for f in ("versions.tf", "provider.tf", "variables.tf", "dashboards.tf", "check_rules.tf",
                  "synthetic_checks.tf", "notification_channels.tf", "outputs.tf"):
            self.assertTrue(os.path.exists(os.path.join(self.out, "terraform", f)), f)

    def test_all_yaml_parses(self):
        for sub in ("dashboards", "check-rules", "synthetic-checks"):
            for f in self._yaml_files(sub):
                with open(os.path.join(self.out, sub, f)) as fh:
                    self.assertIsInstance(yaml.safe_load(fh), dict, f)

    def test_synthetics_alert_monitor_skipped_and_browser_test_skipped(self):
        self.assertEqual([m["name"] for m in self.report["alerts"]], ["Web p95 latency high", "Web error logs"])
        status = {s["name"]: s["status"] for s in self.report["synthetics"]}
        self.assertEqual(status, {"Web health": "translated", "Web login flow": "skipped"})

    def test_queries_translate_to_otel_names(self):
        rule = yaml.safe_load(open(os.path.join(self.out, "check-rules", "web-p95-latency-high.yaml")))
        expr = rule["spec"]["groups"][0]["rules"][0]["expr"]
        self.assertIn('histogram_quantile(0.95', expr)
        self.assertIn('otel_metric_name="http.server.request.duration"', expr)
        self.assertIn('service_name="web"', expr)

    def test_notification_channels_found(self):
        self.assertEqual(sorted(self.report["channels"]), ["oncall_example_com", "slack_web_alerts"])

    def test_dataset_written_to_terraform(self):
        with open(os.path.join(self.out, "terraform", "variables.tf")) as f:
            self.assertIn('default     = "ci"', f.read())


if __name__ == "__main__":
    unittest.main()
