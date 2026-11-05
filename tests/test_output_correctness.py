"""Output that looked right but was misleading. vlad-dash0/migration-tool#3, group 3."""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from dart import cli
from dart.sources.datadog.dashboards import DashboardConverter
from dart.sources.datadog.mapping import Mapping
from dart.sources.datadog import SOURCE
from dart.sources.datadog.monitors import MonitorConverter, plain_name

M = Mapping()
DATADOG = SOURCE.info


def _mon(i, name, query, typ="metric alert"):
    return {"id": i, "name": name, "type": typ, "query": query, "message": "", "tags": [],
            "options": {"thresholds": {"critical": 1}}}


class TemplatedMonitorNameTest(unittest.TestCase):
    def test_plain_name(self):
        self.assertEqual(plain_name("High CPU on {{host.name}}"), "High CPU on host")
        self.assertEqual(plain_name("{{payment.provider.name}} failing"), "payment provider failing")
        self.assertEqual(plain_name("{{#is_alert}}Down{{/is_alert}}"), "Down")

    def test_rule_name_is_plain_and_summary_is_templated(self):
        doc, _ = MonitorConverter(M, {}, DATADOG).convert(
            _mon(1, "High CPU on {{host.name}}", "avg(last_5m):avg:system.cpu.user{*} by {host} > 90"))
        rule = doc["spec"]["groups"][0]["rules"][0]
        self.assertEqual(rule["alert"], "High CPU on host")
        self.assertEqual(rule["annotations"]["summary"], "High CPU on {{ $labels.host_name }}")
        self.assertNotIn("{{host", yaml.safe_dump(doc))


class LogMeasureTest(unittest.TestCase):
    def test_log_measure_monitor_creates_no_rule(self):
        doc, entry = MonitorConverter(M, {}, DATADOG).convert(_mon(
            2, "Payment duration", 'logs("service:payment").index("*").rollup("avg", "@duration").last("5m") > 2',
            "log alert"))
        self.assertIsNone(doc)
        self.assertEqual(entry["status"], "manual")
        self.assertIsNone(entry["promql"])

    def test_log_measure_widget_is_a_placeholder_not_a_count_chart(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "timeseries", "title": "avg duration", "requests": [{"queries": [{
                "data_source": "logs", "name": "q", "indexes": ["*"], "search": {"query": "service:payment"},
                "compute": {"aggregation": "avg", "metric": "@duration"}}],
                "formulas": [{"formula": "q"}], "response_format": "timeseries"}]}}]}
        doc, widgets = DashboardConverter(M, {}, DATADOG).convert(dd)
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["kind"], "Markdown")
        self.assertNotIn("queries", panel["spec"])
        self.assertEqual(widgets[0]["status"], "manual")
        self.assertEqual(widgets[0]["queries"], [])


class TimeSeriesTableSpecTest(unittest.TestCase):
    # perses/plugins timeseriestable/schemas/time-series-table.cue: spec: close({selection?, actions?})
    def test_table_panels_carry_only_schema_keys(self):
        for t in ("toplist", "query_table", "change"):
            dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
                "type": t, "title": t, "requests": [{"q": "avg:system.load.1{*} by {host}"}]}}]}
            doc, _ = DashboardConverter(M, {}, DATADOG).convert(dd)
            plugin = next(iter(doc["spec"]["panels"].values()))["spec"]["plugin"]
            self.assertEqual(plugin["kind"], "TimeSeriesTable", t)
            self.assertLessEqual(set(plugin["spec"]), {"selection", "actions"}, t)


class NameCollisionTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        b = os.path.join(cls.tmp.name, "bundle")
        os.makedirs(os.path.join(b, "synthetics"))
        os.makedirs(os.path.join(b, "dashboards"))
        with open(os.path.join(b, "monitors.json"), "w") as f:
            json.dump([_mon(1, "Checkout errors", "avg(last_5m):avg:a.b{*} > 1"),
                       _mon(2, "Checkout errors", "avg(last_5m):avg:c.d{*} > 1")], f)
        test = {"name": "Status page", "type": "api", "subtype": "http",
                "config": {"request": {"method": "GET", "url": "https://a.example.com"},
                           "assertions": [{"type": "statusCode", "operator": "is", "target": 200}]}}
        for pid, url in (("aaa", "https://a.example.com"), ("bbb", "https://b.example.com")):
            t = json.loads(json.dumps(test))
            t["public_id"], t["config"]["request"]["url"] = pid, url
            with open(os.path.join(b, "synthetics", f"{pid}.json"), "w") as f:
                json.dump(t, f)
        with open(os.path.join(b, "synthetics", "ccc.json"), "w") as f:
            json.dump({"name": "Login flow", "type": "browser", "public_id": "ccc"}, f)
        for did in ("d-1", "d-2"):
            with open(os.path.join(b, "dashboards", f"{did}.json"), "w") as f:
                json.dump({"id": did, "title": "Overview", "layout_type": "ordered", "widgets": []}, f)
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", b, "--out", cls.out])

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def _files(self, sub):
        return sorted(os.listdir(os.path.join(self.out, sub)))

    def test_no_file_is_overwritten(self):
        self.assertEqual(self._files("check-rules"), ["checkout-errors-1.yaml", "checkout-errors-2.yaml"])
        self.assertEqual(self._files("synthetic-checks"), ["status-page-aaa.yaml", "status-page-bbb.yaml"])
        self.assertEqual(self._files("dashboards"), ["overview-d-1.yaml", "overview-d-2.yaml"])

    def test_each_file_keeps_its_own_content(self):
        exprs = set()
        for f in self._files("check-rules"):
            with open(os.path.join(self.out, "check-rules", f)) as fh:
                exprs.add(yaml.safe_load(fh)["spec"]["groups"][0]["rules"][0]["expr"])
        self.assertEqual(len(exprs), 2)

    def test_terraform_keys_and_metadata_names_are_unique(self):
        with open(os.path.join(self.out, "terraform", "check_rules.tf")) as f:
            tf = f.read()
        self.assertIn("checkout_errors_1 =", tf)
        self.assertIn("checkout_errors_2 =", tf)
        with open(os.path.join(self.out, "synthetic-checks", "status-page-bbb.yaml")) as f:
            self.assertEqual(yaml.safe_load(f)["metadata"]["name"], "status-page-bbb")

    def test_browser_skip_line_is_outside_the_table_and_grammatical(self):
        with open(os.path.join(self.out, "migration-report.md")) as f:
            md = f.read()
        self.assertIn("| Synthetic tests | 3 | 2 | 0 | 0 |\n", md)
        self.assertIn("Skipped: 1 browser test (", md)


if __name__ == "__main__":
    unittest.main()
