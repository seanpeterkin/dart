"""Datadog span queries (`spans` dashboard data source, trace-analytics monitors) -> Dash0 span metrics.

Prospect feedback 14: 156 span widgets and 39 span-search monitors were not converted at all.
"""
import json
import re
import unittest

from dart.core.eventquery import SPAN_STATUS_KEY, Filter
from dart.sources.datadog import SOURCE, ddquery as dq, spans
from dart.sources.datadog.dashboards import DashboardConverter

from test_prospect_feedback import convert, mapping, notes


def parse(q, m=None):
    return spans.parse_span_search(q, m or mapping())


def widget(queries, formula):
    # the dashboard declares the variables its queries use, as Datadog requires
    names = sorted(set(re.findall(r"\$([A-Za-z_]\w*)", json.dumps(queries))))
    dd = {"id": "d", "title": "D", "layout_type": "ordered",
          "template_variables": [{"name": n, "prefix": n, "default": "*"} for n in names],
          "widgets": [{"definition": {
              "type": "timeseries", "title": "w", "requests": [{"queries": queries, "formulas": [{"formula": formula}]}]}}]}
    _, widgets = DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)
    return widgets[0]


def span_q(name, search, agg="count", metric=None, group_by=()):
    compute = {"aggregation": agg, **({"metric": metric} if metric else {})}
    return {"data_source": "spans", "name": name, "search": {"query": search}, "compute": compute,
            "group_by": [{"facet": g} for g in group_by]}


class SearchTest(unittest.TestCase):
    def test_fields(self):
        self.assertEqual(parse('service:web env:prod resource_name:"GET /x" @http.status_code:5* -@peer.service:db'), (
            Filter("service.name", "is", ("web",)), Filter("deployment.environment.name", "is", ("prod",)),
            Filter("dash0.operation.name", "is", ("GET /x",)), Filter("http.response.status_code", "is", ("5*",)),
            Filter("peer.service", "is_not", ("db",))))

    def test_status_kind_and_same_field_or(self):
        self.assertEqual(parse("status:error"), (Filter(SPAN_STATUS_KEY, "is", ("ERROR",)),))
        self.assertEqual(parse("status:ok"), (Filter(SPAN_STATUS_KEY, "is_not", ("ERROR",)),))
        self.assertEqual(parse("@span.kind:server"), (Filter("otel.span.kind", "is", ("SERVER",)),))
        self.assertEqual(parse("service:a OR service:b"), (Filter("service.name", "is", ("a", "b")),))

    def test_operation_name_uses_apm_operations(self):
        m = mapping("apm_operations:\n  rpc.handle: {kind: SERVER, filters: {rpc_system: grpc}}\n")
        self.assertEqual(parse("operation_name:rpc.handle", m),
                         (Filter("otel.span.kind", "is", ("SERVER",)), Filter("rpc_system", "is", ("grpc",))))
        self.assertEqual(parse("operation_name:http.server.request"), (Filter("otel.span.kind", "is", ("SERVER",)),))
        with self.assertRaisesRegex(dq.Untranslatable, "apm_operations"):
            parse("operation_name:unknown.op")

    def test_refused_shapes(self):
        for q in ("timeout", "@duration:>1000000", "service:a OR env:b", "status:info"):
            with self.subTest(q=q), self.assertRaises(dq.Untranslatable):
                parse(q)

    def test_value_mapping_applies(self):
        m = mapping("tags:\n  env: {attribute: k8s.cluster.name, values: {production: as-ue2-prod}}\n")
        self.assertEqual(parse("env:production", m), (Filter("k8s.cluster.name", "is", ("as-ue2-prod",)),))

    def test_aggregations(self):
        f = parse("service:web")
        for agg, metric, fn, q in (("count", None, "count", None), ("avg", "@duration", "avg", None),
                                   ("pc95", "@duration", "quantile", 0.95), ("median", "@duration", "quantile", 0.5)):
            eq, _ = spans.event_query(agg, metric, f, ())
            self.assertEqual((eq.fn, eq.q), (fn, q), agg)
        for agg, metric in (("cardinality", "@usr.id"), ("avg", "@http.response_size"), ("min", "@duration")):
            with self.subTest(agg=agg), self.assertRaises(dq.Untranslatable):
                spans.event_query(agg, metric, f, ())


class MonitorTest(unittest.TestCase):
    def test_grouped_count(self):
        doc, e = convert('trace-analytics("service:web status:error").rollup("count").by("resource_name").last("5m") > 10',
                         mtype="trace-analytics alert", message="Errors on {{resource_name.name}}")
        self.assertEqual(e["promql"], 'sum by (dash0_operation_name) (increase({otel_metric_name="dash0.spans", '
                                      'service_name="web", otel_span_status_code="ERROR"}[5m])) > $__threshold')
        self.assertEqual(e["status"], "approximated")
        self.assertIn("indexed spans", notes(e))
        rule = doc["spec"]["groups"][0]["rules"][0]
        self.assertIn("$labels.dash0_operation_name", rule["annotations"]["description"])

    def test_below_count_fires_on_silence(self):
        doc, e = convert('trace-analytics("service:web").rollup("count").last("15m") < 1', mtype="trace-analytics alert")
        self.assertIn("or vector(0)", e["promql"])

    def test_duration_threshold_stays_in_nanoseconds(self):
        doc, e = convert('trace-analytics("service:web").rollup("pc99", "@duration").last("10m") > 2000000000',
                         mtype="trace-analytics alert")
        self.assertTrue(e["promql"].startswith("1e9 * histogram_quantile(0.99, "))
        self.assertIn("nanoseconds", notes(e))

    def test_untranslatable_is_manual(self):
        doc, e = convert('trace-analytics("connection reset").rollup("count").last("5m") > 1', mtype="trace-analytics alert")
        self.assertIsNone(doc)
        self.assertEqual(e["status"], "manual")
        self.assertIn("full-text", notes(e))


class DashboardTest(unittest.TestCase):
    def test_formula_over_span_queries(self):
        w = widget([span_q("e", "service:web status:error", group_by=["resource_name"]),
                    span_q("h", "service:web", group_by=["resource_name"])], "100 * e / h")
        self.assertEqual(w["status"], "approximated")
        self.assertIn('(sum by (dash0_operation_name) (increase({otel_metric_name="dash0.spans", service_name="web", '
                      'otel_span_status_code="ERROR"}[$__interval])))', w["queries"][0]["promql"])

    def test_template_variables_become_filter_variables(self):
        w = widget([span_q("q", "service:web env:$env", "pc95", "@duration")], "q")
        # dash0.spans.duration: a span search covers every span kind and attribute (.red is server spans only)
        self.assertEqual(w["queries"][0]["promql"], '1e9 * histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.duration", '
                                                   'service_name="web", $env}[$__interval])))')

    def test_untranslatable_span_query_is_a_placeholder(self):
        w = widget([span_q("q", "service:web", "cardinality", "@usr.id")], "q")
        self.assertEqual(w["status"], "manual")
        self.assertEqual(w["queries"], [])
        self.assertIn("cardinality", notes(w))


if __name__ == "__main__":
    unittest.main()
