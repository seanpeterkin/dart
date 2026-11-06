"""Findings of the deep review (adversarial review, gap audit and a live Datadog + Dash0 run), each pinned."""
import unittest
from unittest import mock

from dart.core import validate
from dart.sources.datadog import compare, ddquery as dq, spans

from test_prospect_feedback import convert, mapping, notes
from test_span_queries import span_q, widget


def log_alert(q):
    return convert(q, mtype="log alert")[1]


class ScopeTest(unittest.TestCase):
    def test_long_scopes_never_lose_a_filter(self):
        hosts = " OR ".join(f"host:h{i}" for i in range(1, 18))
        _, e = convert(f"avg(last_5m):avg:x.gauge{{({hosts}) AND env:prod}} > 1")
        self.assertIn('deployment_environment_name="prod"', e["promql"])
        self.assertIn('host_name=~"h1|h2|', e["promql"])
        scope = " AND ".join(f"(a{i}:x OR b{i}:y)" for i in range(5))
        with self.assertRaises(dq.Untranslatable):   # 32 real alternatives: refused, never truncated
            dq.split_scope(scope)

    def test_variables_and_not_star(self):
        _, e = convert("avg(last_5m):avg:x.gauge{env:prod OR env:$env} > 1")
        self.assertIn('deployment_environment_name="prod"}[5m]) or avg_over_time({otel_metric_name="x.gauge", $env}', e["promql"])
        for q in ("{!env:$env}", "{env:prod AND NOT *}"):
            _, e = convert(f"avg(last_5m):avg:x.gauge{q} > 1")
            self.assertEqual(e["status"], "manual", q)


class WindowTest(unittest.TestCase):
    def test_rollup_longer_than_the_window_is_the_value(self):
        _, e = convert("max(last_5m):avg:x.gauge{*}.rollup(avg, 600) > 1")
        self.assertEqual(e["promql"], 'avg (avg_over_time({otel_metric_name="x.gauge"}[600s])) > $__threshold')

    def test_time_aggregation_on_every_path(self):
        cases = {
            "max(last_1h):p95:trace.http.server.request{service:a} > 1": "max_over_time((histogram_quantile(0.95, ",
            "max(last_1h):sum:trace.http.server.request.hits{service:a}.as_count().rollup(sum, 300) > 1": "[1h:300s])",
            "max(last_1h):avg:system.disk.in_use{host:a} > 1": "max_over_time((avg (",
            "max(last_1h):sum:system.net.bytes_rcvd{host:a} > 1": "max_over_time((sum (rate(",
        }
        for q, want in cases.items():
            _, e = convert(q)
            self.assertIn(want, e["promql"], q)

    def test_unjoinable_formula_is_refused(self):
        m = mapping("metric_tags:\n  msk.bytes: {env: k8s.cluster.name}\n")
        _, e = convert("avg(last_5m):avg:msk.bytes{*} by {env} / avg:kafka.bytes{*} by {env} > 1", m)
        self.assertEqual(e["status"], "manual")


class MappingTest(unittest.TestCase):
    def test_values_only_entry_keeps_the_attribute(self):
        _, e = convert("avg(last_5m):avg:x.gauge{env:production} > 1", mapping("tags:\n  env: {values: {production: prod-us}}\n"))
        self.assertIn('deployment_environment_name="prod-us"', e["promql"])

    def test_wildcards_expand_against_mapped_values(self):
        m = mapping("tags:\n  env: {attribute: k8s.cluster.name, values: {production: as-ue2-prod, staging: as-ue2-stg}}\n")
        _, e = convert("avg(last_5m):avg:x.gauge{env:prod*} > 1", m)
        self.assertIn("as-ue2-prod", e["promql"])
        self.assertNotIn("prod.*", e["promql"])

    def test_dotted_filter_keys_and_message_labels(self):
        m = mapping("apm_operations:\n  rpc.handle: {kind: SERVER, filters: {rpc.system: grpc}}\n"
                    "metric_tags:\n  msk.bytes: {cluster_name: aws.msk.cluster.name}\n")
        _, e = convert("sum(last_5m):sum:trace.rpc.handle.hits{service:a}.as_count() > 1", m)
        self.assertIn('rpc_system="grpc"', e["promql"])
        doc, _ = convert("avg(last_5m):avg:msk.bytes{*} by {cluster_name} > 1", m, message="on {{cluster_name.name}}")
        self.assertIn("$labels.aws_msk_cluster_name", doc["spec"]["groups"][0]["rules"][0]["annotations"]["description"])


class SpanTest(unittest.TestCase):
    def parse(self, q):
        return spans.parse_span_search(q, mapping())

    def test_variables_are_never_inverted_or_widened(self):
        for q in ("-service:$svc env:prod", "NOT service:$svc env:prod", "service:web OR service:$svc", "service:web OR"):
            with self.subTest(q=q), self.assertRaises(dq.Untranslatable):
                self.parse(q)

    def test_braces_inside_values(self):
        out = spans.with_variables('sum (increase({otel_metric_name="dash0.spans", dash0_operation_name="GET /u/{id}"}[5m]))', ["$svc"])
        self.assertIn('dash0_operation_name="GET /u/{id}", $svc}', out)

    def test_group_by_status_and_operation_name(self):
        self.assertEqual(spans.group_keys(["status", "span.kind"], mapping()), ("otel.span.status.code", "otel.span.kind"))
        with self.assertRaises(dq.Untranslatable):
            spans.group_keys(["operation_name"], mapping())

    def test_time_shift_over_a_span_query(self):
        w = widget([span_q("q", "service:web")], "q - week_before(q)")
        self.assertIn("[$__interval] offset 1w", w["queries"][0]["promql"])

    def test_dashboard_durations_stay_nanoseconds_and_scalars_cover_the_range(self):
        dd = {"id": "d", "title": "D", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "query_value", "title": "w", "requests": [{"queries": [span_q("q", "service:web", "avg", "@duration")],
                                                              "formulas": [{"formula": "q / 1000000"}]}]}}]}
        from dart.sources.datadog import SOURCE
        from dart.sources.datadog.dashboards import DashboardConverter
        doc, widgets = DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)
        self.assertIn("(1e9 * histogram_avg(", widgets[0]["queries"][0]["promql"])
        self.assertIn("[$__range]", widgets[0]["queries"][0]["promql"])
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["spec"]["calculation"], "last-number")

    def test_toplist_limit_and_legacy_format(self):
        w = widget([span_q("q", "service:web", group_by=["resource_name"])], "q")
        self.assertNotIn("topk", w["queries"][0]["promql"])
        dd = {"id": "d", "title": "D", "layout_type": "ordered", "widgets": [{"definition": {"type": "toplist", "title": "t", "requests": [{
            "apm_query": {"index": "trace-search", "search": {"query": "service:web"}, "compute": {"aggregation": "count"},
                          "group_by": [{"facet": "resource_name", "limit": 5}]}}]}}]}
        from dart.sources.datadog import SOURCE
        from dart.sources.datadog.dashboards import DashboardConverter
        _, widgets = DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)
        self.assertTrue(widgets[0]["queries"][0]["promql"].startswith("topk(5, sum by (dash0_operation_name)"))


class LogTest(unittest.TestCase):
    def test_or_across_fields_is_a_union(self):
        e = log_alert('logs("(service:w OR @peer.service:w) status:error").index("*").rollup("count").last("5m") > 1')
        self.assertIn('increase({otel_metric_name="dash0.logs", service_name="w", otel_log_severity_range=~"ERROR|FATAL"}[5m]) or '
                      'increase({otel_metric_name="dash0.logs", peer_service="w", otel_log_severity_range=~"ERROR|FATAL"}[5m])',
                      e["promql"])

    def test_grouping_kept_and_precedence_flagged(self):
        e = log_alert('logs("service:checkout (status:error OR status:warn)").index("*").rollup("count").last("5m") > 1')
        self.assertIn('otel_log_severity_range=~"ERROR|FATAL|WARN"', e["promql"])
        self.assertNotIn(" or ", e["promql"])
        e = log_alert('logs("service:a OR service:b status:error").index("*").rollup("count").last("5m") > 1')
        self.assertEqual(e["status"], "approximated")
        self.assertIn("without parentheses", notes(e))

    def test_below_n_fires_on_silence_and_notes_downgrade(self):
        e = log_alert('logs("service:checkout").index("*").rollup("count").last("15m") < 1')
        self.assertTrue(e["promql"].startswith("((sum (increase("))
        self.assertIn("or vector(0)) < $__threshold", e["promql"])
        e = log_alert('logs("status:fatal").index("*").rollup("count").last("5m") > 1')
        self.assertEqual(e["status"], "approximated")


class ValidateCompareTest(unittest.TestCase):
    def test_a_failed_query_is_an_error_result(self):
        d0 = mock.Mock()
        d0.return_value.query.side_effect = TimeoutError("read timed out")
        rules = [{"promql": "up > $__threshold"}]
        with mock.patch.object(validate, "Dash0", d0), mock.patch("builtins.print"):
            results = validate.queries([], rules)
        self.assertEqual(results[rules[0]["promql_validate"]]["result"], "error")

    def test_delta_up_down_counter_hint(self):
        d0 = mock.Mock()
        d0.return_value.query.return_value = (False, 0, "Prometheus does not support the following combination of "
                                                       "metric type (Sum), temporality (Delta) and monotonicity (false)")
        rules = [{"promql": "x > $__threshold"}]
        with mock.patch.object(validate, "Dash0", d0), mock.patch("builtins.print"):
            results = validate.queries([], rules)
        self.assertIn("deltatocumulative", results[rules[0]["promql_validate"]]["error"])

    def test_compare_maps_values_and_sorts_like_dash0(self):
        m = mapping("tags:\n  env: {attribute: k8s.cluster.name, values: {production: as-ue2-prod}}\n")
        maps = {"env": m.tag("env")[1], "host": m.tag("host")[1]}
        self.assertEqual(compare._key("", ["host", "env"], ["host:zz", "env:production"], maps), "as-ue2-prod,zz")


if __name__ == "__main__":
    unittest.main()
