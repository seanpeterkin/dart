"""Alert correctness: #21, #28, #30, #31, #32, #34, #37."""
import glob
import io
import json
import os
import random
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import requests
import yaml

from dart import cli
from dart.core import terraform
from dart.core.model import SourceError
from dart.core.promql import _BINDS_LOOSER, _top_level, with_threshold
from dart.sources.datadog import SOURCE, ddquery as dq
from dart.sources.datadog.client import Datadog
from dart.sources.datadog.dashboards import DashboardConverter
from dart.sources.datadog.mapping import Mapping
from dart.sources.datadog.monitors import MonitorConverter
from dart.sources.datadog.synthetics import map_locations

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
M = Mapping()
TYPES = {"shop.orders.placed": "count", "shop.queue.depth": "gauge"}


def monitor(query, mid=1, name="m", options=None, mtype="query alert", message=""):
    return {"id": mid, "name": name, "type": mtype, "query": query, "message": message,
            "options": {"thresholds": {"critical": 1}, **(options or {})}, "tags": []}


def convert_monitor(mon, types=TYPES):
    return MonitorConverter(M, types, SOURCE.info).convert(mon)


def strip_threshold(expr):
    for cmp in (">=", "<=", "==", "!=", ">", "<"):
        suffix = f" {cmp} $__threshold"
        if expr.endswith(suffix):
            return expr[: -len(suffix)]
    raise AssertionError(f"no threshold in {expr!r}")


def threshold_binds_whole(expr):
    """True when the comparison with $__threshold applies to the whole expression (#21)."""
    return not _BINDS_LOOSER.search(_top_level(strip_threshold(expr)))


class ThresholdBindingTest(unittest.TestCase):
    """#21: `x or vector(0) < N` means `x or (vector(0) < N)`, which always fires."""

    def test_default_zero_monitor_is_wrapped(self):
        doc, entry = convert_monitor(monitor("sum(last_5m):default_zero(sum:shop.orders.placed{*}.as_count()) < 1"))
        self.assertEqual(entry["promql"],
                         '((sum (increase({otel_metric_name="shop.orders.placed"}[5m]))) or vector(0)) < $__threshold')
        self.assertTrue(threshold_binds_whole(entry["promql"]))
        self.assertEqual(doc["spec"]["groups"][0]["rules"][0]["expr"], entry["promql"])

    def test_with_threshold_leaves_simple_expressions_alone(self):
        self.assertEqual(with_threshold('sum by (a) (rate({b=~"^(?:c|d)$"}[5m]))', ">"), 'sum by (a) (rate({b=~"^(?:c|d)$"}[5m])) > $__threshold')
        self.assertEqual(with_threshold("100 * (a - b) / b", "<"), "100 * (a - b) / b < $__threshold")
        self.assertEqual(with_threshold("a unless b", ">"), "(a unless b) > $__threshold")
        self.assertEqual(with_threshold("count(x < 50) or vector(0)", ">="), "(count(x < 50) or vector(0)) >= $__threshold")

    def test_every_golden_rule_applies_its_threshold_to_the_whole_expression(self):
        files = glob.glob(os.path.join(ROOT, "tests", "golden", "*", "check-rules", "*.yaml"))
        self.assertTrue(files)
        for path in files:
            with open(path) as f:
                expr = yaml.safe_load(f)["spec"]["groups"][0]["rules"][0]["expr"]
            self.assertTrue(threshold_binds_whole(expr), f"{os.path.relpath(path, ROOT)}: {expr}")


class BooleanScopeTest(unittest.TestCase):
    """#28: AND / OR / NOT / parentheses in metric scopes."""

    def sel(self, scope):
        return dq.selector("m", dq.split_filters(scope), dq.Ctx(mapping=M))

    def test_same_key_or_inside_and(self):
        self.assertEqual(self.sel("env:prod AND (role:web OR role:api)"),
                         '{otel_metric_name="m", deployment_environment_name="prod", role=~"(?i)^(?:(?:web|api))$"}')

    def test_same_key_or(self):
        self.assertEqual(self.sel("env:prod OR env:staging"),
                         '{otel_metric_name="m", deployment_environment_name=~"^(?:prod|staging)$"}')

    def test_not_of_same_key_or(self):
        self.assertEqual(self.sel("env:prod AND NOT (role:web OR role:api)"),
                         '{otel_metric_name="m", deployment_environment_name="prod", role!~"(?i)^(?:(?:web|api))$"}')

    def test_commas_and_and_mix(self):
        self.assertEqual(self.sel("env:prod,$host AND role:web"),
                         '{otel_metric_name="m", deployment_environment_name="prod", $host, role=~"(?i)^(?:web)$"}')

    def test_plain_comma_scopes_unchanged(self):
        self.assertEqual(dq.split_filters("env:prod,!host:canary-*,$env"), ["env:prod", "!host:canary-*", "$env"])
        self.assertEqual(dq.split_filters("*"), [])
        self.assertEqual(dq.split_filters("role IN (web, api)"), ["role IN (web, api)"])

    def test_cross_key_or_needs_review(self):
        for scope in ("env:prod OR role:web", "NOT (env:prod AND role:web)", "(env:prod AND role:web) OR role:api"):
            with self.assertRaises(dq.Untranslatable, msg=scope):
                dq.split_filters(scope)

    def test_cross_key_or_monitor_is_a_union_of_selectors(self):
        doc, entry = convert_monitor(monitor("avg(last_5m):avg:shop.queue.depth{env:prod OR role:web} > 5"))
        self.assertIsNotNone(doc)
        self.assertEqual(entry["status"], "translated")
        self.assertEqual(entry["promql"], 'avg ((avg_over_time({otel_metric_name="shop.queue.depth", '
                         'deployment_environment_name="prod"}[5m]) or avg_over_time({otel_metric_name="shop.queue.depth", '
                         'role=~"(?i)^(?:web)$"}[5m]))) > $__threshold')


class MetricMetadataTest(unittest.TestCase):
    """#30: metadata failures are errors; an unknown type is flagged."""

    def client(self, status):
        resp = requests.Response()
        resp.status_code = status
        dd = Datadog(site="datadoghq.com", api_key="k", app_key="a")
        return dd, mock.patch.object(dd, "_get", side_effect=requests.HTTPError(response=resp))

    def test_404_means_no_metadata(self):
        dd, patch = self.client(404)
        with patch:
            self.assertEqual(dd.metric_metadata("x"), {})

    def test_403_fails_clearly(self):
        dd, patch = self.client(403)
        with patch, self.assertRaises(SourceError) as cm:
            dd.metric_metadata("x")
        self.assertIn("metrics_read", str(cm.exception))

    def test_unknown_type_is_approximated(self):
        doc, entry = convert_monitor(monitor("avg(last_5m):sum:req.count{*} > 5"), types={})
        self.assertEqual(entry["status"], "approximated")
        self.assertIn("metric type of `req.count` unknown; assumed gauge", " ".join(entry["notes"]))

    def test_known_type_is_not_flagged(self):
        doc, entry = convert_monitor(monitor("sum(last_5m):sum:shop.orders.placed{*}.as_count() > 5"))
        self.assertEqual(entry["status"], "translated")


class ApmPlaceholderTest(unittest.TestCase):
    """#31: no `vector(0) /* ... */` in rules or panels."""

    def test_apdex_monitor_creates_no_rule(self):
        doc, entry = convert_monitor(monitor("avg(last_5m):avg:trace.servlet.request.apdex{*} < 0.8"))
        self.assertIsNone(doc)
        self.assertEqual(entry["status"], "manual")
        self.assertIn("no Dash0 equivalent", entry["notes"][0])

    def test_apdex_widget_is_a_placeholder(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "timeseries", "title": "Apdex", "requests": [{"q": "avg:trace.servlet.request.apdex{*}"}]}}]}
        doc, widgets = DashboardConverter(M, {}, SOURCE.info).convert(dd)
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["kind"], "Markdown")
        self.assertEqual(widgets[0]["status"], "manual")
        self.assertNotIn("/*", yaml.safe_dump(doc))


class DroppedBehaviourTest(unittest.TestCase):
    """#32: dropped Datadog alerting behaviour is approximated, not translated."""

    def test_each_dropped_option(self):
        for opt, val in (("notify_no_data", True), ("renotify_interval", 30), ("evaluation_delay", 60),
                         ("require_full_window", True), ("new_group_delay", 60)):
            doc, entry = convert_monitor(monitor("avg(last_5m):avg:shop.queue.depth{*} > 5", options={opt: val}))
            self.assertEqual(entry["status"], "approximated", opt)
            self.assertTrue(any(f"`{opt}=" in n for n in entry["notes"]), opt)

    def test_grouped_default_zero_is_noted(self):
        doc, entry = convert_monitor(
            monitor("sum(last_5m):default_zero(sum:shop.orders.placed{*} by {region}.as_count()) < 1"))
        self.assertEqual(entry["status"], "approximated")
        self.assertIn("default_zero()", " ".join(entry["notes"]))


class OrderIndependenceTest(unittest.TestCase):
    """#34: monitor order in the bundle does not change the output."""

    def run_convert(self, monitors, out):
        bundle = tempfile.mkdtemp()
        with open(os.path.join(bundle, "monitors.json"), "w") as f:
            json.dump(monitors, f)
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", bundle, "--out", out, "--dataset", "t"])
        files = {}
        for d, _, names in os.walk(out):
            for n in names:
                with open(os.path.join(d, n), "rb") as f:
                    files[os.path.relpath(os.path.join(d, n), out)] = f.read()
        return files

    def test_shuffled_monitors_give_identical_output(self):
        mons = [monitor(f"avg(last_5m):avg:shop.queue.depth{{queue:q{i}}} > {i}", mid=100 + i,
                        name="Queue deep" if i < 3 else f"Other {i}", message=f"@slack-team-{i % 2}")
                for i in range(6)]
        with tempfile.TemporaryDirectory() as tmp:
            a = self.run_convert(mons, os.path.join(tmp, "a"))
            shuffled = mons[:]
            random.Random(7).shuffle(shuffled)
            b = self.run_convert(shuffled, os.path.join(tmp, "b"))
        self.assertEqual(sorted(a), sorted(b))
        self.assertEqual(a, b)
        rules = sorted(k for k in a if k.startswith("check-rules/"))
        self.assertIn("check-rules/queue-deep-100.yaml", rules)
        self.assertNotIn("check-rules/queue-deep.yaml", rules)


class ChannelKeyTest(unittest.TestCase):
    """#37: channel keys never overwrite each other."""

    def test_hcl_key_folds_punctuation(self):
        self.assertEqual(terraform.hcl_key("slack-ops_alerts"), terraform.hcl_key("slack-ops-alerts"))

    def test_colliding_handles_get_distinct_keys(self):
        mons = [monitor("avg(last_5m):avg:shop.queue.depth{*} > 1", mid=1, name="a", message="@slack-ops_alerts"),
                monitor("avg(last_5m):avg:shop.queue.depth{*} > 2", mid=2, name="b", message="@slack-ops-alerts")]
        with tempfile.TemporaryDirectory() as tmp:
            files = OrderIndependenceTest.run_convert(self, mons, os.path.join(tmp, "o"))
        tf = files[os.path.join("terraform", "notification_channels.tf")].decode()
        self.assertIn('slack_ops_alerts   = { type = "slack", name = "slack-ops-alerts"', tf)
        self.assertIn('slack_ops_alerts_2 = { type = "slack", name = "slack-ops_alerts"', tf)


class TranslatorUnitTest(unittest.TestCase):
    """#37: unit tests for the translator pieces no test covered directly."""

    def test_translate_filter(self):
        ctx = dq.Ctx(mapping=M)
        self.assertEqual(dq.translate_filter("service:web", ctx), ['service_name="web"'])
        self.assertEqual(dq.translate_filter("!host:canary-*", ctx), ['host_name!~"^(?:canary-.*)$"'])
        self.assertEqual(dq.translate_filter("$env", ctx), ["$env"])
        self.assertEqual(dq.translate_filter("sku:SKU-1", ctx), ['sku=~"(?i)^(?:SKU-1)$"'])

    def test_tag_exists_filter_is_a_non_empty_check(self):
        """`tag:*` keeps only series that have the tag; `=~".*"` would also match series without it."""
        ctx = dq.Ctx(mapping=M)
        cases = {
            "team:*": ['team!=""'], "!team:*": ['team=""'], "team:**": ['team!=""'],
            "team IN (*)": ['team!=""'], "team IN (web, *)": ['team!=""'], "!team IN (*)": ['team=""'],
            "team NOT IN (*, web)": ['team=""'], "team:(* OR web)": ['team!=""'],
            "!team:(* OR web)": ['team=""'], "resource_name:*": ['resource_name!=""'],
            # a wildcard with any literal still needs the regex, and plain values stay as they were
            "team:pay*": ['team=~"(?i)^(?:pay.*)$"'], "!team:*pay*": ['team!~"(?i)^(?:.*pay.*)$"'],
            "team:?": ['team=~"^(?:.)$"'], "team IN (web, api)": ['team=~"(?i)^(?:(?:web|api))$"'],
            "team:web": ['team=~"(?i)^(?:web)$"'], "host:canary-1": ['host_name="canary-1"'],
        }
        for term, want in cases.items():
            with self.subTest(term=term):
                self.assertEqual(dq.translate_filter(term, ctx), want)
        self.assertEqual(ctx.status, "translated")
        self.assertEqual(dq.translate_filter("resource_name:*", dq.Ctx(mapping=M), "apm"),
                         ['dash0_operation_name!=""'])

    def test_threshold_assembly_in_monitors(self):
        for cmp in (">", "<", ">=", "<="):
            doc, entry = convert_monitor(monitor(f"avg(last_5m):avg:shop.queue.depth{{*}} {cmp} 5"))
            self.assertTrue(entry["promql"].endswith(f" {cmp} $__threshold"), cmp)

    def test_map_locations(self):
        notes = []
        self.assertEqual(map_locations(["aws:us-east-1", "aws:eu-central-1"], notes), ["us-north-virginia", "de-frankfurt"])
        self.assertEqual(notes, [])
        self.assertEqual(map_locations(["aws:ap-southeast-2"], notes), ["au-melbourne"])
        self.assertIn("no Dash0 location in the same metro", notes[0])
        self.assertEqual(map_locations(["aws:us-east-1", "aws:us-east-2"], []), ["us-north-virginia"])


if __name__ == "__main__":
    unittest.main()
