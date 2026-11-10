"""Findings of the deep review (adversarial review, gap audit and a live Datadog + Dash0 run), each pinned."""
import argparse
import contextlib
import io
import json
import os
import re
import shutil
import tempfile
import unittest
from unittest import mock

from dart.core import validate
from dart.core.model import SourceError
from dart.sources.datadog import SOURCE, compare, ddquery as dq, spans
from dart.sources.datadog.dashboards import DashboardConverter
from dart.sources.datadog.monitors import parse_handles

from test_prospect_feedback import convert, mapping, notes
from test_span_queries import span_q, widget

FIXTURES = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "datadog")


def log_alert(q):
    return convert(q, mtype="log alert")[1]


class ScopeTest(unittest.TestCase):
    def test_long_scopes_never_lose_a_filter(self):
        hosts = " OR ".join(f"host:h{i}" for i in range(1, 18))
        _, e = convert(f"avg(last_5m):avg:x.gauge{{({hosts}) AND env:prod}} > 1")
        self.assertIn('deployment_environment_name="prod"', e["promql"])
        self.assertIn('host_name=~"^(?:h1|h2|', e["promql"])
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


class UnsampledTest(unittest.TestCase):
    """Server operations always read dash0.spans.red, as Dash0's service views do (SUP-1834: Dash0 leaves some
    spans out of it by design). `apm_unsampled: true` only makes the stored-span translations exact."""

    def test_server_operations_read_red_with_or_without_apm_unsampled(self):
        for m in (mapping(), mapping("apm_unsampled: true\n")):
            _, e = convert("sum(last_15m):sum:trace.http.server.request.hits{service:a}.as_count() > 1", m)
            self.assertIn('histogram_count(increase({otel_metric_name="dash0.spans.red"', e["promql"])
            self.assertEqual(e["status"], "translated")
            self.assertIn("Dash0's RED metric", notes(e))
            _, e = convert("avg(last_5m):p95:trace.http.server.request{service:a} > 1", m)
            self.assertIn('dash0.spans.red", otel_span_kind="SERVER"', e["promql"])

    def test_apm_unsampled_makes_stored_span_translations_exact(self):
        q = "avg(last_5m):p95:trace.http.client.request{service:a} > 1"
        _, e = convert(q)
        self.assertEqual(e["status"], "approximated")
        _, e = convert(q, mapping("apm_unsampled: true\n"))
        self.assertIn('dash0.spans.duration", otel_span_kind="CLIENT"', e["promql"])
        self.assertEqual(e["status"], "translated")

    def test_span_count_note_says_retune(self):
        e = convert('trace-analytics("service:a").rollup("count").last("5m") > 1', mtype="trace-analytics alert")[1]
        self.assertIn("may need retuning", notes(e))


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
        self.assertIn('increase({otel_metric_name="dash0.logs", service_name="w", otel_log_severity_range="ERROR"}[5m]) or '
                      'increase({otel_metric_name="dash0.logs", peer_service="w", otel_log_severity_range="ERROR"}[5m])',
                      e["promql"])

    def test_grouping_kept_and_precedence_flagged(self):
        e = log_alert('logs("service:checkout (status:error OR status:warn)").index("*").rollup("count").last("5m") > 1')
        self.assertIn('otel_log_severity_range=~"^(?:ERROR|WARN)$"', e["promql"])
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


class DegenerateInputTest(unittest.TestCase):
    """Fuzzed monitor queries: each one either translates faithfully or is refused, never a crash or a wrong rule."""

    def status(self, q, mtype="query alert"):
        return convert(q, mtype=mtype)[1]

    def test_refused_not_crashed(self):
        for q in ("avg(last_5m):avg:x.gauge{*}.rollup(max, 0) > 1", "avg(last_0m):avg:x.gauge{*} > 1",
                  "avg(last_5m):abs(100) > 1", "avg(last_5m):avg:x.gauge{$env-} > 1",
                  "avg(last_5m):avg:x.gauge{*} by {1_000host} > 1", "avg(last_5m):avg:x.gauge{*} * 1e309 > 1",
                  "avg(last_5m):top(avg:x.gauge{*}, 5, 'mean) > 1",
                  "avg(last_5m):" + "(" * 300 + "avg:x.gauge{*}" + ")" * 300 + " > 1"):
            with self.subTest(q=q[:60]):
                self.assertEqual(self.status(q)["status"], "manual")

    def test_span_and_log_or_with_parentheses_and_variables(self):
        e = self.status('trace-analytics("service:a OR (service:b env:prod)").rollup("count").last("5m") > 1',
                        "trace-analytics alert")
        self.assertEqual(e["status"], "manual")
        e = log_alert('logs("service:checkout OR env:$env").index("*").rollup("count").last("5m") > 1')
        self.assertEqual(e["status"], "manual")
        e = log_alert('logs("service:a OR (service:b env:prod)").index("*").rollup("count").last("5m") > 1')
        self.assertIn('service_name="a"}[5m]) or increase({otel_metric_name="dash0.logs", service_name="b", '
                      'deployment_environment_name="prod"}', e["promql"])

    def test_in_lists_stay_case_insensitive(self):
        e = self.status("avg(last_5m):avg:x.gauge{kube_namespace NOT IN (payments)} > 1")
        self.assertIn('k8s_namespace_name!~"(?i)^(?:payments)$"', e["promql"])

    def test_count_is_not_scaled_and_zero_timeshift_is_no_offset(self):
        e = self.status("avg(last_5m):count:system.cpu.user{*} > 1")
        self.assertIn("count (", e["promql"])
        self.assertNotIn("100 *", e["promql"])
        e = self.status("avg(last_5m):timeshift(avg:x.gauge{*}, 0) > 1")
        self.assertNotIn("offset", e["promql"])

    def test_union_with_a_variable_keeps_both_sides(self):
        e = self.status("avg(last_5m):avg:x.gauge{env:$env OR env:prod} > 1")
        self.assertIn('$env}[5m]) or avg_over_time({otel_metric_name="x.gauge", deployment_environment_name="prod"}',
                      e["promql"])

    def test_handles_and_messages_of_any_type(self):
        self.assertEqual(parse_handles(5), [])
        self.assertEqual(parse_handles(None), [])
        doc, e = convert("avg(last_5m):avg:x.gauge{*} > 1", message=5)
        self.assertNotEqual(e["status"], "manual")

    def test_malformed_dashboards_convert(self):
        for dd in ({"id": "d", "title": 5, "widgets": []},
                   {"id": "d", "title": "T", "template_variables": [{"prefix": "env"}], "widgets": []},
                   {"id": "d", "title": "T", "widgets": [{"definition": None}, "junk"]},
                   {"id": "d", "title": "T", "layout_type": "free",
                    "widgets": [{"definition": {"type": "note"}, "layout": {"x": "1.5"}}]},
                   {"id": "d", "title": "T", "widgets": 7}):
            with self.subTest(dd=dd):
                doc, _ = DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)
                self.assertEqual(doc["kind"], "PersesDashboard")


class BundleTest(unittest.TestCase):
    def setUp(self):
        self.b = os.path.join(tempfile.mkdtemp(), "bundle")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.b), ignore_errors=True)
        shutil.copytree(FIXTURES, self.b)

    def run_convert(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return SOURCE.convert(argparse.Namespace(mapping=None), self.b)

    def test_stray_files_and_missing_names(self):
        with open(os.path.join(self.b, "dashboards", ".DS_Store"), "wb") as f:
            f.write(b"\x00\x01binary")
        with open(os.path.join(self.b, "synthetics", "README.txt"), "w") as f:
            f.write("notes")
        path = os.path.join(self.b, "monitors.json")
        with open(path) as f:
            mons = json.load(f)
        del mons[0]["name"]
        mons[1]["message"] = 5
        with open(path, "w") as f:
            json.dump(mons, f)
        result = self.run_convert()
        self.assertIn(f"Datadog monitor {mons[0]['id']}", [a.name for a in result.check_rules])

    def test_broken_json_is_a_source_error(self):
        with open(os.path.join(self.b, "synthetics", "x.json"), "w") as f:
            f.write("{bad")
        with self.assertRaisesRegex(SourceError, "x.json is not readable JSON"):
            self.run_convert()
        os.remove(os.path.join(self.b, "synthetics", "x.json"))
        with open(os.path.join(self.b, "monitors.json"), "w") as f:
            json.dump({"not": "a list"}, f)
        with self.assertRaisesRegex(SourceError, "should hold a JSON list"):
            self.run_convert()


class ComparisonFindingsTest(unittest.TestCase):
    """Found by comparing DART with another Datadog -> Dash0 migrator (2026-11-09)."""

    def test_every_emitted_regex_is_anchored(self):
        """Dash0 matches `=~` unanchored (`service_name=~"check"` also matches `checkout`), so every regex in
        every golden output must match whole values: `^(?:...)$`, with `(?i)` in front when case-insensitive."""
        literal = re.compile(r'(?:=~|!~)\s*"((?:[^"\\]|\\.)*)"')
        whole = re.compile(r"(?:\(\?i\))?\^\(\?:.*\)\$", re.S)
        golden = os.path.join(os.path.dirname(os.path.abspath(__file__)), "golden")
        found = 0
        for d, _, names in os.walk(golden):
            for n in names:
                with open(os.path.join(d, n), encoding="utf-8") as f:
                    for rx in literal.findall(f.read().replace('\\"', '"')):
                        found += 1
                        self.assertRegex(rx, whole, os.path.join(d, n))
        self.assertGreater(found, 20)

    def test_scopes_match_whole_values(self):
        cases = {
            "host:a OR host:b": 'host_name=~"^(?:a|b)$"',
            "host:web-*": 'host_name=~"^(?:web-.*)$"',
            "kube_namespace:payments": 'k8s_namespace_name=~"(?i)^(?:payments)$"',
            "kube_namespace NOT IN (payments, billing)": 'k8s_namespace_name!~"(?i)^(?:(?:payments|billing))$"',
        }
        for scope, want in cases.items():
            with self.subTest(scope=scope):
                _, e = convert(f"avg(last_5m):avg:x.gauge{{{scope}}} > 1")
                self.assertIn(want, e["promql"])

    def test_hand_written_template_regexes_are_anchored(self):
        _, e = convert("avg(last_5m):avg:system.mem.usable{host:a} > 1")
        self.assertIn('system_memory_state=~"^(?:', e["promql"])
        self.assertNotRegex(e["promql"], r'=~"(?!\^|\(\?i\)\^)')

    def test_variable_names_with_hyphens_and_dots(self):
        """integrations-core uses names like `Device-ID` and `device.ip`; `$Device-ID` was read as `$Device`
        plus a negated full-text term `ID`, dropping most logs."""
        dd = {"id": "d", "title": "D", "layout_type": "ordered",
              "template_variables": [{"name": "Device-ID", "prefix": "@device_id", "default": "*"},
                                     {"name": "device.ip", "prefix": "host", "default": "10.0.0.1"},
                                     {"name": "Device", "prefix": "service", "default": "*"}],
              "widgets": [
                  {"definition": {"type": "timeseries", "title": "logs", "requests": [{
                      "response_format": "timeseries",
                      "queries": [{"data_source": "logs", "name": "q", "search": {"query": "@device_id:$Device-ID $Device"},
                                   "indexes": ["*"], "compute": {"aggregation": "count"}, "group_by": []}],
                      "formulas": [{"formula": "q"}]}]}},
                  {"definition": {"type": "timeseries", "title": "load", "requests": [{
                      "q": "avg:system.load.1{$device.ip,$Device-ID.value}"}]}}]}
        doc, widgets = DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)
        variables = {v["spec"]["name"]: v["spec"]["display"]["name"] for v in doc["spec"]["variables"]}
        self.assertEqual(variables, {"Device_ID": "Device-ID", "device_ip": "device.ip", "Device": "Device"})
        log_q, load_q = (w["queries"][0]["promql"] for w in widgets)
        self.assertIn("$Device_ID", log_q)
        self.assertIn("$Device,", log_q.replace("$Device}", "$Device,"))
        self.assertNotIn("otel_log_body", log_q)
        self.assertIn("$device_ip", load_q)
        self.assertNotIn("$device,", load_q.replace("$device}", "$device,"))


class CorrectnessFixesTest(unittest.TestCase):
    """Correctness fixes from the comparison with another migrator (2026-11-09), each checked live where it
    changes what a query reads."""

    def test_log_numeric_ranges_are_integer_regexes(self):
        """`@http.status_code:>=500` became the literal `http_status_code=">=500"`, which never matches."""
        from dart.sources.datadog.logs import Untranslatable as LogsUntranslatable, logs_selector, logtable_filters
        m = mapping()
        self.assertIn('http_status_code=~"^(?:[5-9][0-9]{2}|[1-9][0-9]{3,})$"', logs_selector("@http.status_code:>=500", m, []))
        self.assertIn('http_status_code=~"^(?:5[0-9][0-9])$"', logs_selector("@http.status_code:[500 TO 599]", m, []))
        self.assertIn('http_status_code!~"^(?:4[0-9][0-9])$"', logs_selector("-@http.status_code:[400 TO 499]", m, []))
        self.assertIn('http_status_code=~"^(?:50[1-9]|', logs_selector("@http.status_code:{500 TO *}", m, []))
        self.assertEqual(logtable_filters("@http.status_code:[500 TO 599]", m, []),
                         [{"key": "http.status_code", "operator": "matches", "value": "^(?:5[0-9][0-9])$"}])
        for q in ("@duration:>1.5", "@http.status_code:<0"):
            with self.subTest(q=q), self.assertRaises(LogsUntranslatable):
                logs_selector(q, m, [])

    def test_int_range_regex_matches_exactly_the_range(self):
        from dart.core.logs import int_range_regex
        for lo, hi in ((0, 0), (0, 9), (5, 5), (10, 19), (99, 1000), (123, 4567), (499, 501), (500, None), (0, None)):
            rx = re.compile(f"^(?:{int_range_regex(lo, hi)})$")
            for n in range(0, 6000):
                self.assertEqual(bool(rx.match(str(n))), n >= lo and (hi is None or n <= hi), (lo, hi, n))
            for text in ("0500", "-5", "5.0", ""):
                self.assertFalse(rx.match(text), (lo, hi, text))

    def test_monitor_formulas_aggregate_per_point(self):
        """Datadog applies a formula per point, then the time aggregation: max(a/b), not max(a)/max(b)."""
        _, e = convert("max(last_1h):avg:x.used{*} / avg:x.max{*} > 0.9")
        self.assertTrue(e["promql"].startswith("max_over_time(((avg (avg_over_time({otel_metric_name=\"x.used\"}[1m]))) / "
                                               "(avg (avg_over_time({otel_metric_name=\"x.max\"}[1m]))))[1h:1m])"), e["promql"])
        _, e = convert("avg(last_5m):clamp_min(avg:x.gauge{*}, 0) > 1")
        self.assertIn("avg_over_time((clamp_min(avg (avg_over_time(", e["promql"])
        # Datadog's documented as_count rule: sum/avg of as_count queries is a ratio of totals
        _, e = convert("sum(last_4h):sum:a.count{*}.as_count() / sum:b.count{*}.as_count() > 0.1")
        self.assertTrue(e["promql"].startswith('(sum (increase({otel_metric_name="a.count"}[4h]))) / '), e["promql"])
        _, e = convert("avg(last_1h):avg:x.used{*}.rollup(avg, 300) / avg:x.max{*}.rollup(avg, 300) > 0.9")
        self.assertIn("[1h:300s])", e["promql"])

    def test_byte_units_follow_datadog_metadata(self):
        """OTel reports bytes; Datadog has system.mem.* in bytes from the Datadog exporter (checked live) but in
        MiB from the Datadog Agent, so the unit comes from Datadog's metric metadata."""
        def run(units, m=None):
            mon = {"id": 1, "name": "m", "type": "query alert", "query": "avg(last_5m):avg:system.mem.used{host:a} > 8000",
                   "message": "", "options": {"thresholds": {"critical": 8000}}, "tags": []}
            from dart.sources.datadog.monitors import MonitorConverter
            return MonitorConverter(m or mapping(), {}, SOURCE.info, units).convert(mon)[1]
        e = run({"system.mem.used": "mebibyte"})
        self.assertIn(") / 1048576 > $__threshold", e["promql"])
        self.assertEqual(e["status"], "translated")
        e = run({"system.mem.used": "byte"})
        self.assertNotIn("1048576", e["promql"])
        self.assertEqual(e["status"], "translated")
        e = run({})
        self.assertNotIn("1048576", e["promql"])
        self.assertEqual(e["status"], "approximated")
        self.assertIn("unit in Datadog is unknown", notes(e))
        e = run({}, mapping("host_metrics:\n  system.mem.used: {otel: system.memory.usage, filters: {system_memory_state: used}, divide: 1048576}\n"))
        self.assertIn(") / 1048576", e["promql"])

    def test_counter_host_metrics_average_devices(self):
        _, e = convert("avg(last_5m):avg:system.net.bytes_rcvd{*} by {host} > 1000")
        self.assertTrue(e["promql"].startswith("avg by (host_name) (rate("), e["promql"])

    def test_dashboard_gauges_average_each_interval(self):
        """A chart point is the average of its interval, Datadog's default gauge rollup (live: a queue-depth
        panel read 10% high from one instant sample)."""
        def dash(q):
            ctx = dq.Ctx(mapping=mapping(), mode="dashboard", window="$__interval", metric_types={"x.gauge": "gauge"})
            return dq.translate(dq.parse(q), ctx).expr
        self.assertEqual(dash("avg:x.gauge{*} by {host}"),
                         'avg by (host_name) (avg_over_time({otel_metric_name="x.gauge"}[$__interval]))')
        self.assertEqual(dash("max:x.gauge{*}.rollup(max)"), 'max (max_over_time({otel_metric_name="x.gauge"}[$__interval]))')


class RobustnessFixesTest(unittest.TestCase):
    """Crashes and silent drops found by feeding DART hostile input (2026-11-09). Each one used to lose the whole
    run, write invalid PromQL, or drop an item without a word."""

    def dash(self, widgets, tvars=()):
        dd = {"id": "d", "title": "D", "layout_type": "ordered", "template_variables": list(tvars), "widgets": widgets}
        return DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)

    def mon(self, **fields):
        from dart.sources.datadog.monitors import MonitorConverter
        mon = {"id": 1, "name": "m", "type": "query alert", "query": "avg(last_5m):avg:x.gauge{*} > 1", "message": "",
               "options": {"thresholds": {"critical": 1}}, "tags": [], **fields}
        return MonitorConverter(mapping(), {}, SOURCE.info).convert(mon)[1]

    def test_widgets_without_definition_or_type_are_placeholders(self):
        good = {"definition": {"type": "note", "content": "hi"}}
        for bad in ({}, {"definition": None}, {"definition": {"title": "t"}}):
            with self.subTest(bad=bad):
                _, widgets = self.dash([bad, good])
                self.assertEqual([w["status"] for w in widgets][0], "manual")
                self.assertEqual(widgets[0]["type"], "unknown")
        _, widgets = self.dash([None, "junk", 5, [], good])
        self.assertEqual([w["status"] for w in widgets], ["manual"] * 4 + ["translated"])

    def test_nested_groups_keep_their_panels(self):
        leaf = {"definition": {"type": "timeseries", "title": "leaf", "requests": [{"q": "avg:x.gauge{*}"}]}}
        inner = {"definition": {"type": "group", "title": "inner", "widgets": [leaf]}}
        _, widgets = self.dash([{"definition": {"type": "group", "title": "outer", "widgets": [inner]}}])
        self.assertEqual([w["widget"] for w in widgets], ["leaf"])
        self.assertIn("avg_over_time", widgets[0]["queries"][0]["promql"])

    def test_query_widget_without_queries_is_not_translated(self):
        _, widgets = self.dash([{"definition": {"type": "timeseries", "title": "empty"}}])
        self.assertEqual(widgets[0]["status"], "manual")

    def test_undeclared_variable_is_removed_with_a_note(self):
        _, widgets = self.dash([{"definition": {"type": "timeseries", "title": "w",
                                                "requests": [{"q": "avg:x.gauge{$nope,env:prod}"}]}}])
        self.assertNotIn("$nope", widgets[0]["queries"][0]["promql"])
        self.assertEqual(widgets[0]["status"], "approximated")
        self.assertIn("`$nope` is not a variable", notes(widgets[0]))

    def test_free_form_variables(self):
        """A variable without a prefix holds a whole tag; it became an `is_set` filter on an attribute literally
        named after the variable, which empties every panel using it."""
        w = [{"definition": {"type": "timeseries", "title": "w", "requests": [{"q": "avg:x.gauge{$scope}"}]}}]
        doc, widgets = self.dash(w, [{"name": "scope", "default": "env:prod"}])
        spec = doc["spec"]["variables"][0]["spec"]
        self.assertEqual((spec["attributeKey"], spec["values"]), ("deployment.environment.name", ["prod"]))
        self.assertIn("$scope", widgets[0]["queries"][0]["promql"])
        doc, widgets = self.dash(w, [{"name": "scope", "default": "*"}])
        self.assertEqual(doc["spec"].get("variables", []), [])
        self.assertNotIn("$scope", widgets[0]["queries"][0]["promql"])
        self.assertIn("free-form variable", notes(widgets[0]))

    def test_log_group_by_object_form(self):
        q = {"data_source": "logs", "name": "q", "indexes": ["*"], "search": {"query": "service:web"},
             "compute": {"aggregation": "count"}, "group_by": {"fields": ["service"], "limit": 10}}
        _, widgets = self.dash([{"definition": {"type": "timeseries", "title": "w", "requests": [
            {"response_format": "timeseries", "queries": [q], "formulas": [{"formula": "q"}]}]}}])
        self.assertIn("sum by (service_name)", widgets[0]["queries"][0]["promql"])

    def test_monitor_without_query_or_type_is_for_review(self):
        for fields, why in (({"query": None}, "has no query"), ({"type": None}, "has no type")):
            with self.subTest(fields=fields):
                e = self.mon(**fields)
                self.assertEqual(e["status"], "manual")
                self.assertIn(why, notes(e))
                self.assertIsInstance(e["query"], str)
                self.assertIsInstance(e["type"], str)

    def test_thresholds_must_be_finite_numbers(self):
        for crit in (float("inf"), float("nan"), "ninety", [], True):
            with self.subTest(crit=crit):
                e = self.mon(options={"thresholds": {"critical": crit}})
                self.assertEqual(e["status"], "manual")
                self.assertIsNone(e["promql"])

    def test_recovery_thresholds_cumsum_and_division_by_zero(self):
        e = self.mon(options={"thresholds": {"critical": 1, "critical_recovery": 0.5}})
        self.assertEqual(e["status"], "approximated")
        self.assertIn("critical_recovery=0.5", notes(e))
        self.assertEqual(self.mon(query="avg(last_5m):cumsum(avg:x.gauge{*}) > 1")["status"], "manual")
        self.assertEqual(self.mon(query="avg(last_5m):avg:x.gauge{*} / 0 > 1")["status"], "manual")
        e = self.mon(options={"thresholds": {"critical": 1}, "threshold_windows": {"trigger_window": "5m", "recovery_window": "1m"}})
        self.assertIn('{"recovery_window": "1m", "trigger_window": "5m"}', notes(e))

    def test_dashboard_count_rollup_interval_is_kept(self):
        ctx = dq.Ctx(mapping=mapping(), mode="dashboard", window="$__interval", metric_types={"x.count": "count"})
        pq = dq.translate(dq.parse("sum:x.count{*}.as_count().rollup(sum, 3600)"), ctx)
        self.assertEqual(pq.expr, 'sum (increase({otel_metric_name="x.count"}[3600s]))')
        self.assertEqual(ctx.status, "approximated")


class BundleRobustnessTest(unittest.TestCase):
    def setUp(self):
        self.b = os.path.join(tempfile.mkdtemp(), "bundle")
        self.addCleanup(shutil.rmtree, os.path.dirname(self.b), ignore_errors=True)
        shutil.copytree(FIXTURES, self.b)

    def run_convert(self):
        with contextlib.redirect_stdout(io.StringIO()):
            return SOURCE.convert(argparse.Namespace(mapping=None), self.b)

    def write(self, rel, data, mode="w"):
        path = os.path.join(self.b, rel)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, mode) as f:
            f.write(data)

    def test_byte_order_mark_and_a_directory_named_json(self):
        with open(os.path.join(self.b, "monitors.json"), "rb") as f:
            raw = f.read()
        self.write("monitors.json", b"\xef\xbb\xbf" + raw, "wb")
        os.makedirs(os.path.join(self.b, "dashboards", "dir.json"))
        self.assertTrue(self.run_convert().check_rules)

    def test_deeply_nested_json_is_a_source_error(self):
        self.write("dashboards/deep.json", '{"id": "x", "widgets": [], "junk": ' + "[" * 50000 + "]" * 50000 + "}")
        with self.assertRaisesRegex(SourceError, "nested too deeply"):
            self.run_convert()

    def test_monitor_folder_and_definition_wrapper(self):
        with open(os.path.join(self.b, "monitors.json")) as f:
            mons = json.load(f)
        os.remove(os.path.join(self.b, "monitors.json"))
        for i, m in enumerate(mons):
            self.write(f"monitors/m{i}.json", json.dumps({"version": 2, "title": m.get("name"), "definition": m}))
        rules = self.run_convert().check_rules
        self.assertEqual(len(rules), len([m for m in mons if m.get("type") != "synthetics alert"]))
        self.assertTrue(all(r.report["query"] for r in rules))

    def test_synthetics_alert_without_its_test_is_for_review(self):
        with open(os.path.join(self.b, "monitors.json")) as f:
            mons = json.load(f)
        mons.append({"id": 99, "name": "browser check", "type": "synthetics alert", "query": "", "message": ""})
        with open(os.path.join(self.b, "monitors.json"), "w") as f:
            json.dump(mons, f)
        shutil.rmtree(os.path.join(self.b, "synthetics"))
        entry = next(r.report for r in self.run_convert().check_rules if r.report["id"] == 99)
        self.assertEqual(entry["status"], "manual")
        self.assertIn("synthetic test is not in the export", notes(entry))

    def test_out_that_is_a_file_is_a_clear_error(self):
        from dart import cli
        out = os.path.join(os.path.dirname(self.b), "out-file")
        with open(out, "w") as f:
            f.write("x")
        with self.assertRaises(SystemExit) as cm, contextlib.redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", self.b, "--out", out, "--dataset", "t"])
        self.assertIn("is not a directory", str(cm.exception.code))


class RuleEnablingTest(unittest.TestCase):
    """Approximated rules are created disabled: an approximation can page on a condition the source never
    alerted on, so it starts off until someone has checked it (2026-11-10)."""

    def rule(self, query, **opts):
        doc, e = convert(query, **opts)
        return doc["spec"]["groups"][0]["rules"][0]["annotations"], e

    def test_translated_on_approximated_off_with_the_reason(self):
        ann, e = self.rule("avg(last_5m):avg:system.cpu.user{host:a} > 90")
        self.assertEqual((e["status"], ann["dash0-enabled"]), ("translated", "true"))
        ann, e = self.rule("avg(last_5m):avg:x.unknown{*} > 1")
        self.assertEqual((e["status"], ann["dash0-enabled"]), ("approximated", "false"))
        self.assertTrue(ann["description"].startswith("[MIGRATION: approximated, created disabled; enable after checking] "))
        self.assertIn("assumed gauge", ann["description"])


class CoverageFixesTest(unittest.TestCase):
    """Datadog features DART refused or got wrong, found on DataDog/integrations-core (2026-11-09)."""

    def dash(self, definition):
        dd = {"id": "d", "title": "D", "layout_type": "ordered", "widgets": [{"definition": definition}]}
        return DashboardConverter(mapping(), {}, SOURCE.info).convert(dd)

    @staticmethod
    def logq(name, search, agg="count", metric=None, group_by=()):
        return {"data_source": "logs", "name": name, "indexes": ["*"], "search": {"query": search},
                "compute": {"aggregation": agg, **({"metric": metric} if metric else {})},
                "group_by": [{"facet": g} for g in group_by]}

    def test_list_stream_of_logs_is_a_log_table(self):
        doc, widgets = self.dash({"type": "list_stream", "title": "errors", "requests": [{
            "columns": [{"field": "status_line"}, {"field": "timestamp"}, {"field": "host"}, {"field": "@http.url"}],
            "query": {"data_source": "logs_stream", "query_string": "service:web status:error", "indexes": []},
            "response_format": "event_list"}]})
        self.assertEqual(widgets[0]["status"], "translated")
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertIn("LogTable", json.dumps(panel))
        self.assertIn("http.url", json.dumps(panel))
        _, widgets = self.dash({"type": "list_stream", "title": "issues", "requests": [{
            "query": {"data_source": "issue_stream", "query_string": ""}, "response_format": "event_list"}]})
        self.assertEqual(widgets[0]["status"], "manual")

    def test_formulas_over_log_queries(self):
        _, widgets = self.dash({"type": "timeseries", "title": "error %", "requests": [{
            "response_format": "timeseries", "formulas": [{"formula": "100 * errors / total"}],
            "queries": [self.logq("errors", "service:web status:error"), self.logq("total", "service:web")]}]})
        self.assertEqual(widgets[0]["status"], "translated")
        e = widgets[0]["queries"][0]["promql"]
        self.assertIn('otel_log_severity_range="ERROR"', e)
        self.assertEqual(e.count("increase({otel_metric_name=\"dash0.logs\""), 2)

    def test_log_cardinality_counts_distinct_values(self):
        _, widgets = self.dash({"type": "query_value", "title": "users", "requests": [{
            "response_format": "scalar", "formulas": [{"formula": "q"}],
            "queries": [self.logq("q", "service:web", "cardinality", "@usr.id")]}]})
        self.assertEqual(widgets[0]["queries"][0]["promql"],
                         'count (sum by (usr_id) (increase({otel_metric_name="dash0.logs", service_name="web"}[$__range])) > 0)')

    def test_log_group_by_status_is_the_severity(self):
        _, widgets = self.dash({"type": "timeseries", "title": "by status", "requests": [{
            "response_format": "timeseries", "formulas": [{"formula": "q"}],
            "queries": [self.logq("q", "service:web", group_by=["status"])]}]})
        self.assertIn("sum by (otel_log_severity_range)", widgets[0]["queries"][0]["promql"])

    def test_status_error_is_error_only(self):
        """The Datadog exporter sends OTel FATAL logs as `fatal`, which Datadog files as `emergency`."""
        from dart.sources.datadog.logs import logs_selector
        self.assertIn('otel_log_severity_range="ERROR"', logs_selector("status:error", mapping(), []))
        self.assertIn('otel_log_severity_range="FATAL"', logs_selector("status:emergency", mapping(), []))

    def test_sunburst_of_events_reads_the_whole_range_once(self):
        doc, _ = self.dash({"type": "sunburst", "title": "s", "requests": [{
            "response_format": "scalar", "formulas": [{"formula": "q"}],
            "queries": [self.logq("q", "service:web", group_by=["service"])]}]})
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["spec"]["calculation"], "last-number")


if __name__ == "__main__":
    unittest.main()
