"""Fixes from a prospect's first migration run (14 items; see each test's docstring)."""
import os
import tempfile
import unittest

from dart.core.validate import _for_validation
from dart.sources.datadog import SOURCE, ddquery as dq
from dart.sources.datadog.dashboards import DashboardConverter
from dart.sources.datadog.mapping import Mapping
from dart.sources.datadog.monitors import MonitorConverter, parse_handles
from dart.sources.datadog.synthetics import SyntheticsConverter

TYPES = {"x.gauge": "gauge", "x.count": "count", "kafka.bytes": "gauge", "msk.bytes": "gauge"}


def mapping(yaml_text=None):
    if not yaml_text:
        return Mapping()
    fd, path = tempfile.mkstemp(suffix=".yaml")
    with os.fdopen(fd, "w") as f:
        f.write(yaml_text)
    try:
        return Mapping(path)
    finally:
        os.remove(path)


def convert(query, m=None, mtype="query alert", message="", mid=1):
    mon = {"id": mid, "name": "m", "type": mtype, "query": query, "message": message,
           "options": {"thresholds": {"critical": 1}}, "tags": []}
    return MonitorConverter(m or mapping(), TYPES, SOURCE.info).convert(mon)


def notes(entry):
    return " ".join(entry["notes"])


class CrashTest(unittest.TestCase):
    """1: a negative function argument crashed the whole convert; one bad item never stops the run."""

    def test_negative_arguments(self):
        for q, want in (("clamp_min(avg:x.gauge{*}, -1)", ", -1)"), ("clamp_max(avg:x.gauge{*}, -(2))", ", -2)"),
                        ("timeshift(avg:x.gauge{*}, -3600)", "offset 3600s")):
            with self.subTest(q=q):
                doc, e = convert(f"avg(last_5m):{q} > 1")
                self.assertIsNotNone(doc, e["notes"])
                self.assertIn(want, e["promql"])

    def test_converter_bug_becomes_needs_review(self):
        conv = MonitorConverter(mapping(), TYPES, SOURCE.info)
        conv._convert = lambda mon: 1 / 0
        doc, e = conv.convert({"id": 7, "name": "boom", "type": "query alert", "query": "q", "message": "@slack-ops"})
        self.assertIsNone(doc)
        self.assertEqual(e["status"], "manual")
        self.assertIn("ZeroDivisionError", notes(e))
        self.assertEqual(e["channels"][0]["handle"], "@slack-ops")

    def test_synthetic_and_widget_bugs_become_needs_review(self):
        conv = SyntheticsConverter(SOURCE.info)
        conv._convert = lambda t: {}["boom"]
        doc, e = conv.convert({"public_id": "a", "name": "t", "type": "api", "subtype": "http"})
        self.assertIsNone(doc)
        self.assertEqual((e["status"], e["type"]), ("manual", "api/http"))
        dconv = DashboardConverter(mapping(), TYPES, SOURCE.info)
        dconv._build = lambda *a: {}["x"]
        doc, widgets = dconv.convert({"id": "d", "title": "D", "layout_type": "ordered", "widgets": [
            {"definition": {"type": "timeseries", "title": "w", "requests": [{"q": "avg:x.gauge{*}"}]}}]})
        self.assertEqual(widgets[0]["status"], "manual")
        self.assertIn("KeyError", notes(widgets[0]))


class RollupWindowTest(unittest.TestCase):
    """2: a monitor's time aggregation survives `.rollup()`."""

    def test_gauge_rollup_keeps_the_monitor_window(self):
        doc, e = convert("min(last_1h):avg:x.gauge{*}.rollup(max, 300) < 1")
        self.assertEqual(e["promql"], 'min_over_time((avg (max_over_time({otel_metric_name="x.gauge"}[300s])))'
                                      '[1h:300s]) < $__threshold')

    def test_count_rollup_sets_the_bucket(self):
        doc, e = convert("max(last_1h):sum:x.count{*}.as_count().rollup(sum, 300) > 1")
        self.assertEqual(e["promql"], 'max_over_time((sum (increase({otel_metric_name="x.count"}[300s])))'
                                      '[1h:300s]) > $__threshold')

    def test_last_and_dashboards_are_unchanged(self):
        doc, e = convert("last(last_1h):avg:x.gauge{*}.rollup(max, 300) < 1")
        self.assertTrue(e["promql"].startswith("avg (max_over_time("))


class ScopeTest(unittest.TestCase):
    """3: wildcards in scope lists, nested AND/OR and cross-tag OR (a union of selectors)."""

    def test_wildcards_among_terms(self):
        doc, e = convert("avg(last_5m):avg:x.gauge{*,*,*,$env,$pod_name,kube_namespace:default} > 1")
        self.assertIn('{otel_metric_name="x.gauge", $env, $pod_name, k8s_namespace_name=~"(?i)default"}', e["promql"])

    def test_or_of_conjunctions(self):
        doc, e = convert("avg(last_5m):avg:x.gauge{$env AND ((service:a AND resource_name:x) OR "
                         "(service:b AND resource_name:y))} > 1")
        self.assertEqual(e["status"], "translated")
        self.assertIn('({otel_metric_name="x.gauge", $env, service_name="a", resource_name=~"(?i)x"} or '
                      '{otel_metric_name="x.gauge", $env, service_name="b", resource_name=~"(?i)y"})', e["promql"])

    def test_cross_tag_or_counts_each_series_once(self):
        doc, e = convert("sum(last_5m):sum:x.count{service:w OR peer.service:w}.as_count() > 1")
        self.assertEqual(e["promql"], 'sum ((increase({otel_metric_name="x.count", service_name="w"}[5m]) or '
                                      'increase({otel_metric_name="x.count", peer_service=~"(?i)w"}[5m]))) > $__threshold')

    def test_de_morgan_and_same_key_merge(self):
        self.assertEqual(dq.split_scope("NOT (env:prod AND role:web)"), [["!env:prod"], ["!role:web"]])
        self.assertEqual(dq.split_scope("env:prod OR env:staging"), [["env:(prod OR staging)"]])
        self.assertEqual(dq.split_scope("a:1 AND (b:2 OR b:3)"), [["a:1", "b:(2 OR 3)"]])
        self.assertEqual(dq.split_scope("env:prod OR *"), [[]])

    def test_too_many_alternatives_needs_review(self):
        scope = " AND ".join(f"(a{i}:x OR b{i}:y)" for i in range(5))   # 2^5 alternatives
        with self.assertRaises(dq.Untranslatable):
            dq.split_scope(scope)


class TagValueMappingTest(unittest.TestCase):
    """4: map a tag's values as well as its name (metrics, log searches and dashboard variables)."""

    M = """
tags:
  env:
    attribute: k8s.cluster.name
    values: {production: as-ue2-prod}
log_fields:
  env:
    attribute: k8s.cluster.name
    values: {production: as-ue2-prod}
"""

    def test_metric_and_log_values(self):
        m = mapping(self.M)
        doc, e = convert("avg(last_5m):avg:x.gauge{env:production} > 1", m)
        self.assertIn('k8s_cluster_name="as-ue2-prod"', e["promql"])
        doc, e = convert('logs("env:production status:error").index("*").rollup("count").last("5m") > 1', m,
                         mtype="log alert")
        self.assertIn('k8s_cluster_name="as-ue2-prod"', e["promql"])
        doc, e = convert("avg(last_5m):avg:x.gauge{env IN (production, staging)} > 1", m)
        self.assertIn('k8s_cluster_name=~"as-ue2-prod|staging"', e["promql"])

    def test_dashboard_variable_default(self):
        doc, _ = DashboardConverter(mapping(self.M), TYPES, SOURCE.info).convert(
            {"id": "d", "title": "D", "layout_type": "ordered", "widgets": [],
             "template_variables": [{"name": "env", "prefix": "env", "default": "production"}]})
        spec = doc["spec"]["variables"][0]["spec"]
        self.assertEqual((spec["attributeKey"], spec["values"]), ("k8s.cluster.name", ["as-ue2-prod"]))


class PerMetricTagTest(unittest.TestCase):
    """5: one tag, different attributes per metric."""

    def test_metric_tags_override(self):
        m = mapping("""
tags: {cluster_name: kafka.cluster.alias}
metric_tags:
  msk.bytes: {cluster_name: aws.msk.cluster.name}
""")
        _, kafka = convert("avg(last_5m):avg:kafka.bytes{cluster_name:main} by {cluster_name} > 1", m)
        _, msk = convert("avg(last_5m):avg:msk.bytes{cluster_name:main} by {cluster_name} > 1", m)
        self.assertIn('kafka_cluster_alias=~"(?i)main"', kafka["promql"])
        self.assertIn("by (kafka_cluster_alias)", kafka["promql"])
        self.assertIn('aws_msk_cluster_name=~"(?i)main"', msk["promql"])
        self.assertIn("by (aws_msk_cluster_name)", msk["promql"])


class ApmOperationTest(unittest.TestCase):
    """6 and 7: operations select their spans; trace.* metrics are flagged as sampled."""

    def test_operation_filters(self):
        m = mapping("""
apm_operations:
  rpc.handle: {kind: SERVER, filters: {rpc_system: grpc, dash0_operation_name: "~handle.*"}}
apm_unsampled: true
""")
        doc, e = convert("sum(last_5m):sum:trace.rpc.handle.hits{service:a}.as_count() > 1", m)
        self.assertIn('otel_span_kind="SERVER", rpc_system="grpc", dash0_operation_name=~"handle.*"', e["promql"])
        self.assertEqual(e["status"], "translated")

    def test_unknown_operation_and_sampling_are_flagged(self):
        doc, e = convert("sum(last_5m):sum:trace.method.call.hits{service:a}.as_count() > 1")
        self.assertEqual(e["status"], "approximated")
        self.assertIn("`method.call` is not in the mapping's `apm_operations`", notes(e))
        self.assertIn("before sampling", notes(e))
        doc, e = convert("sum(last_5m):sum:trace.http.server.request.hits{service:a}.as_count() > 1")
        self.assertEqual(e["status"], "approximated")
        self.assertNotIn("apm_operations", notes(e))


class DefaultZeroTest(unittest.TestCase):
    """8: a missing metric never validates as a healthy 0."""

    def test_validation_drops_the_fill(self):
        doc, e = convert("sum(last_5m):default_zero(sum:x.count{*}.as_count()) < 1")
        self.assertIn("or vector(0)", e["promql"])
        self.assertIn("checks the query without the fill", notes(e))
        self.assertNotIn("vector(0)", _for_validation(e["promql"]))
        self.assertEqual(_for_validation("((sum (rate(x[5m]))) or vector(0)) < $__threshold"), "((sum (rate(x[5m]))))")


class HandleTest(unittest.TestCase):
    """13: a handle repeated in alert and recovery blocks is one channel."""

    def test_repeated_handle(self):
        msg = "{{#is_alert}}@slack-ops @pagerduty-db{{/is_alert}} {{#is_recovery}}@slack-ops{{/is_recovery}}"
        self.assertEqual([c["handle"] for c in parse_handles(msg)], ["@slack-ops", "@pagerduty-db"])


if __name__ == "__main__":
    unittest.main()
