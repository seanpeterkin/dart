"""Sentry query -> EventQuery -> PromQL (dart.sources.sentry.query). seanpeterkin/dart#14, phase B."""
import unittest

from dart.core.eventquery import Filter, build
from dart.sources.sentry.options import SentryOptions, project_filter, resolve_project
from dart.sources.sentry.query import ERRORS_SIGNAL, translate, worse

EAP = "events_analytics_platform"
SPANS = ["trace_item_span"]
LOGS = ["trace_item_log"]
NOMAP = SentryOptions()
PROJECTS = [{"id": "1", "slug": "backend"}, {"id": "2", "slug": "web"}]
SEEN = []   # every Translation built here, for the invariant check


def tr(aggregate="count()", conditions="", columns=(), dataset=EAP, event_types=SPANS, opts=NOMAP, extra=(), **kw):
    t = translate(dataset, event_types, aggregate, conditions, list(columns), opts, extra, **kw)
    SEEN.append(t)
    return t


def backend():
    return [project_filter("backend", NOMAP)]


class SpansTest(unittest.TestCase):
    def test_p95_with_op_env_and_project(self):
        t = tr("p95(span.duration)", "span.op:http.server environment:prod", extra=backend())
        b = build(t.query, "15m")
        self.assertEqual(
            b.expr,
            'histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", '
            'http_request_method!="", deployment_environment_name="prod", service_name="backend"}[15m])))')
        self.assertEqual(b.unit, "seconds")
        self.assertEqual(t.status, "approximated")
        self.assertTrue(any("span.op" in n for n in t.notes), t.notes)
        self.assertTrue(any("assumed service.name" in n for n in t.notes), t.notes)

    def test_env_count_without_project_is_translated(self):
        t = tr("count()", "environment:prod")
        self.assertEqual(t.status, "translated", t.notes)
        self.assertEqual(t.notes, [])
        self.assertEqual(build(t.query, "5m").expr,
                         'sum (increase({otel_metric_name="dash0.spans", deployment_environment_name="prod"}[5m]))')

    def test_count_of_span_duration_is_count(self):
        t = tr("count(span.duration)")
        self.assertEqual((t.query.fn, t.status), ("count", "translated"))

    def test_failure_rate(self):
        t = tr("failure_rate()")
        self.assertEqual(t.query.fn, "error_ratio")
        self.assertEqual(t.status, "approximated")
        self.assertEqual(build(t.query, "5m").unit, "ratio")

    def test_failure_count(self):
        t = tr("failure_count()")
        self.assertEqual(t.query.fn, "count")
        self.assertIn(Filter("otel.span.status.code", "is", ("ERROR",)), t.query.filters)
        self.assertEqual(t.status, "approximated")

    def test_rates(self):
        t = tr("epm()")
        self.assertEqual((t.query.fn, t.query.per, t.status), ("rate", 60, "translated"))
        self.assertTrue(build(t.query, "5m").expr.startswith("60 * "))
        t = tr("sps()")
        self.assertEqual((t.query.fn, t.query.per, t.status), ("rate", 1, "translated"))

    def test_quantiles_and_percentile(self):
        self.assertEqual(tr("p50(span.duration)").query.q, 0.5)
        self.assertEqual(tr("p99(span.duration)").query.q, 0.99)
        t = tr("percentile(span.duration, 0.9)")
        self.assertEqual((t.query.fn, t.query.q, t.status), ("quantile", 0.9, "translated"))
        for agg in ("p100(span.duration)", "max(span.duration)"):
            t = tr(agg)
            self.assertEqual((t.query.q, t.status), (1.0, "approximated"), agg)

    def test_avg_and_sum_duration(self):
        self.assertEqual((tr("avg(span.duration)").query.fn, tr("avg(span.duration)").status), ("avg", "translated"))
        self.assertEqual(tr("sum(span.duration)").query.fn, "sum")

    def test_transaction_needs_segment_context(self):
        t = tr("count()", 'transaction:"GET /x" is_transaction:true')
        e = build(t.query, "5m").expr
        self.assertIn('dash0_operation_name="GET /x"', e)
        self.assertEqual(e.count('otel_span_kind="SERVER"'), 1, e)
        self.assertEqual(t.status, "approximated")
        t = tr("count()", 'transaction:"GET /x"')
        self.assertEqual(t.status, "manual")
        self.assertIsNone(t.query)

    def test_transactions_dataset(self):
        t = tr("p95(transaction.duration)", dataset="transactions", event_types=["transaction"])
        self.assertEqual((t.query.signal, t.query.fn, t.query.q), ("spans", "quantile", 0.95))
        self.assertIn(Filter("otel.span.kind", "is", ("SERVER",)), t.query.filters)
        self.assertEqual(t.status, "approximated")

    def test_group_by_column(self):
        t = tr("count()", columns=["http.response_status_code"])
        self.assertEqual(t.query.group_by, ("http.response.status_code",))
        self.assertEqual(t.status, "translated")

    def test_span_status(self):
        t = tr("count()", "span.status:internal_error")
        self.assertIn('otel_span_status_code="ERROR"', build(t.query, "5m").expr)
        self.assertEqual(t.status, "approximated")
        t = tr("count()", "span.status:ok")
        self.assertIn('otel_span_status_code=~"^(?:OK|UNSET)$"', build(t.query, "5m").expr)
        self.assertEqual(t.status, "approximated")

    def test_unknown_key_passes_through_approximated(self):
        t = tr("count()", "my.attr:1")
        self.assertIn('my_attr="1"', build(t.query, "5m").expr)
        self.assertEqual(t.status, "approximated")
        self.assertTrue(any("assumed" in n for n in t.notes), t.notes)

    def test_or_list_and_negation_reach_promql(self):
        # AND binds tighter than OR: without parentheses this is prod OR (stage AND method), not translatable
        self.assertEqual(tr("count()", "environment:prod OR environment:stage !http.method:[GET,HEAD]").status,
                         "manual")
        t = tr("count()", "(environment:prod OR environment:stage) !http.method:[GET,HEAD]")
        self.assertIn('deployment_environment_name=~"^(?:prod|stage)$", http_request_method!~"^(?:GET|HEAD)$"',
                      build(t.query, "5m").expr)
        self.assertEqual(t.status, "translated")


class UnitTest(unittest.TestCase):
    """F2: thresholds are scaled ms -> s from Built.unit, never from the aggregate string."""

    def test_unit_per_aggregate(self):
        expected = {
            "p95(span.duration)": "seconds", "avg(span.duration)": "seconds", "sum(span.duration)": "seconds",
            "max(span.duration)": "seconds", "percentile(span.duration,0.5)": "seconds",
            # mentions span.duration but counts spans: scaling a threshold of 1600 here would give 1.6, not 1600
            "count(span.duration)": "count",
            "count()": "count", "failure_count()": "count", "failure_rate()": "ratio",
            "epm()": "per_minute", "eps()": "per_second",
        }
        for agg, unit in expected.items():
            self.assertEqual(build(tr(agg).query, "5m").unit, unit, agg)
        t = tr("p95(transaction.duration)", dataset="transactions", event_types=["transaction"])
        self.assertEqual(build(t.query, "5m").unit, "seconds")


class ErrorsTest(unittest.TestCase):
    def test_errors_count_is_exception_span_events(self):
        t = tr("count()", dataset="events", event_types=["error"])
        self.assertEqual(t.query.signal, ERRORS_SIGNAL)
        self.assertEqual(t.query.signal, "span_events")
        self.assertIn(Filter("otel.span.event.name", "is", ("exception",)), t.query.filters)
        self.assertEqual(build(t.query, "5m").expr,
                         'sum (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception"}[5m]))')
        self.assertEqual(t.status, "approximated")
        self.assertTrue(any("exception span events" in n for n in t.notes), t.notes)

    def test_error_events_widget_type(self):
        t = tr("count()", dataset=None, event_types=None, widget_type="error-events")
        self.assertIn("dash0.span.events", build(t.query, "5m").expr)
        self.assertEqual(t.status, "approximated")

    def test_error_type_and_free_text(self):
        t = tr("count()", "error.type:ValueError", dataset="events", event_types=["error", "default"])
        self.assertIn('exception_type="ValueError"', build(t.query, "5m").expr)
        self.assertEqual(tr("count()", "timeout", dataset="events", event_types=["error"]).status, "manual")


class LogsTest(unittest.TestCase):
    def test_severity_and_free_text(self):
        t = tr("count()", "severity:error timeout", event_types=LOGS)
        e = build(t.query, "5m").expr
        self.assertEqual(e, 'sum (increase({otel_metric_name="dash0.logs", otel_log_severity_range="ERROR", '
                            'otel_log_body=~"(?i)^(?:.*timeout.*)$"}[5m]))')
        self.assertEqual(t.status, "approximated")


class ManualTest(unittest.TestCase):
    def test_manual_cases(self):
        cases = [
            dict(aggregate="count_unique(user)"),
            dict(aggregate="apdex(300)"),
            dict(aggregate="avg(measurements.lcp)"),
            dict(aggregate="foo(bar)"),
            dict(aggregate="equation|count()/2"),
            dict(aggregate="min(span.duration)"),
            dict(aggregate="count()", event_types=["trace_item_metric"]),
            dict(aggregate="count()", conditions="span.duration:>5s"),
            dict(aggregate="count()", columns=["user.email"]),
            dict(aggregate="count()", conditions="span.description:*select*"),
            dict(aggregate="count()", dataset="events", event_types=None),
            dict(aggregate="count()", dataset=None, event_types=None, widget_type="issue"),
            dict(aggregate="avg(span.duration)", dataset="events", event_types=["error"]),
            dict(aggregate="count()", conditions="project.id:1"),
        ]
        for kw in cases:
            t = tr(**kw)
            self.assertEqual(t.status, "manual", kw)
            self.assertIsNone(t.query, kw)
            self.assertTrue(t.notes, kw)

    def test_unknown_aggregate_never_counts(self):
        t = tr("count_if(span.op,equals,db)")
        self.assertIsNone(t.query)
        self.assertIn("count_if", " ".join(t.notes))


class ProjectTest(unittest.TestCase):
    def test_map_vs_identity(self):
        mapped = SentryOptions(project_map={"backend": "checkout"})
        t = tr("count()", "project:backend", opts=mapped)
        self.assertIn('service_name="checkout"', build(t.query, "5m").expr)
        self.assertTrue(any("from --project-map" in n for n in t.notes), t.notes)
        self.assertEqual(t.status, "approximated")
        t = tr("count()", "project:backend")
        self.assertIn('service_name="backend"', build(t.query, "5m").expr)
        self.assertTrue(any("assumed" in n for n in t.notes), t.notes)
        self.assertEqual(t.status, "approximated")

    def test_project_filter_parity(self):
        """F1: search term, detector projectId and dashboard projects give one filter and one note."""
        via_search = tr("count()", "project:backend")
        slug, err = resolve_project("1", PROJECTS)
        self.assertIsNone(err)
        via_detector = project_filter(slug, NOMAP)
        via_dashboard = project_filter([resolve_project(1, PROJECTS)[0]], NOMAP)
        self.assertEqual(via_detector, via_dashboard)
        f, note = via_detector
        self.assertEqual(via_search.query.filters, (f,))
        self.assertEqual(via_search.notes, [note])
        via_id = tr("count()", "project.id:1", projects=PROJECTS)
        self.assertEqual((via_id.query.filters, via_id.notes), ((f,), [note]))

    def test_several_projects_one_filter_one_note(self):
        f, note = project_filter(["backend", "web"], SentryOptions(project_map={"web": "frontend"}))
        self.assertEqual(f, Filter("service.name", "is", ("backend", "frontend")))
        self.assertIn("backend", note)
        self.assertIn("frontend", note)

    def test_resolve_project_absent_vs_unknown(self):
        self.assertEqual(resolve_project(1, PROJECTS), ("backend", None))
        missing, unknown = resolve_project("1", None), resolve_project("99", PROJECTS)
        self.assertIsNone(missing[0])
        self.assertIsNone(unknown[0])
        self.assertNotEqual(missing[1], unknown[1])
        self.assertIn("99", unknown[1])


class StatusTest(unittest.TestCase):
    def test_worse(self):
        self.assertEqual(worse("translated", "approximated"), "approximated")
        self.assertEqual(worse("manual", "approximated"), "manual")
        self.assertEqual(worse("approximated", "manual"), "manual")
        self.assertEqual(worse("translated", "translated"), "translated")

    def test_invariant_query_none_iff_manual(self):
        for agg in ("count()", "epm()", "eps()", "failure_rate()", "failure_count()", "avg(span.duration)",
                    "p95(span.duration)", "max(span.duration)", "min(span.duration)", "apdex(300)", "foo(bar)",
                    "p95(transaction.duration)"):
            for cond in ("", "span.op:db", "span.op:queue", "transaction:x", "timeout", "a:1 OR b:2"):
                tr(agg, cond)
                tr(agg, cond, dataset="events", event_types=["error"])
                tr(agg, cond, event_types=LOGS)
        self.assertGreater(len(SEEN), 200)
        for t in SEEN:
            self.assertEqual(t.query is None, t.status == "manual", t)


class ReviewFixesTest(unittest.TestCase):
    """PR #20 review: queries that were wrong but reported translated or approximated."""

    def assert_manual(self, cond, **kw):
        t = tr("count()", cond, **kw)
        self.assertEqual((t.status, t.query), ("manual", None), (cond, t.notes))

    def test_sentry_namespaces_and_negations_are_manual(self):
        for cond in ("!transaction.op:pageload", "transaction.op:pageload", "!span.duration:0", "span.duration:5s",
                     "timestamp:-24h", "timestamp.to_day:2024-01-01", "measurements.lcp:1", "sdk.name:python",
                     "platform:python", "!os.name:linux", "!browser.name:Chrome", "!device.family:iPhone",
                     "!geo.country_code:DE", "span.self_time:1", "!my.attr:1", "!has:my.attr"):
            self.assert_manual(cond)
        self.assert_manual("span.duration:5s", event_types=LOGS)

    def test_unit_suffixed_value_on_duration_or_size_key_is_manual(self):
        for cond in ("db.duration:5s", "http.response.body.size:10kb", "cache.item_size:2mb"):
            self.assert_manual(cond)

    def test_plain_pass_through_still_approximated(self):
        t = tr("count()", "my.attr:1 has:http.route")
        self.assertEqual(t.status, "approximated")
        self.assertIn('my_attr="1", http_route!=""', build(t.query, "5m").expr)

    def test_columns_in_sentry_namespaces_are_manual(self):
        for col in ("transaction.op", "measurements.lcp", "span.duration"):
            self.assertEqual(tr("count()", columns=[col]).status, "manual", col)

    def test_log_severity_synonyms(self):
        for value, level in (("warning", "WARN"), ("WARN", "WARN"), ("critical", "FATAL"), ("Fatal", "FATAL"),
                             ("information", "INFO"), ("info", "INFO"), ("err", "ERROR"), ("error", "ERROR"),
                             ("debug", "DEBUG"), ("TRACE", "TRACE")):
            t = tr("count()", f"severity:{value}", event_types=LOGS)
            self.assertEqual(t.status, "approximated", value)
            self.assertIn(f'otel_log_severity_range="{level}"', build(t.query, "5m").expr, value)
        t = tr("count()", "severity:[warning,err]", event_types=LOGS)
        self.assertIn('otel_log_severity_range=~"^(?:WARN|ERROR)$"', build(t.query, "5m").expr)
        for value in ("bogus", "warn*", "notice"):
            self.assert_manual(f"severity:{value}", event_types=LOGS)

    def test_span_status_cancelled_and_unknown_are_manual(self):
        for value in ("cancelled", "unknown", "unknown_error", "bogus"):
            self.assert_manual(f"span.status:{value}")
        for value in ("internal_error", "deadline_exceeded", "unavailable", "permission_denied"):
            t = tr("count()", f"span.status:{value}")
            self.assertIn('otel_span_status_code="ERROR"', build(t.query, "5m").expr, value)
        t = tr("count()", "span.status:[ok,internal_error]")
        self.assertIn('otel_span_status_code=~"^(?:OK|UNSET|ERROR)$"', build(t.query, "5m").expr)


class ReReviewTest(unittest.TestCase):
    """PR #20 re-review: B-F."""

    def test_negation_on_documented_span_labels_is_faithful(self):
        for cond, matcher in (("!http.route:/health*", 'http_route!~"^(?:/health.*)$"'),
                              ("!service.name:checkout", 'service_name!="checkout"'),
                              ("!resource.service.name:checkout", 'service_name!="checkout"'),
                              ("!dash0.operation.name:x", 'dash0_operation_name!="x"'),
                              ("!dash0.operation.type:db", 'dash0_operation_type!="db"'),
                              ("!has:http.route", 'http_route=""')):
            t = tr("count()", cond)
            self.assertEqual(t.status, "approximated", (cond, t.notes))
            self.assertIn(matcher, build(t.query, "5m").expr, cond)

    def test_negation_on_other_unmapped_keys_stays_manual(self):
        for cond in ("!has:my.attr", "!has:http.target", "!http.target:/x", "!otel.span.kind:SERVER"):
            t = tr("count()", cond)
            self.assertEqual((t.status, t.query), ("manual", None), cond)

    def test_resource_namespaces_positive_pass_through(self):
        for cond, matcher in (("os.name:linux", 'os_name="linux"'), ("browser.name:Chrome", 'browser_name="Chrome"'),
                              ("device.family:iPhone", 'device_family="iPhone"'),
                              ("geo.country_code:DE", 'geo_country_code="DE"')):
            t = tr("count()", cond)
            self.assertEqual(t.status, "approximated", (cond, t.notes))
            self.assertIn(matcher, build(t.query, "5m").expr, cond)
        for cond in ("sdk.name:python", "platform:python", "transaction.op:pageload", "measurements.lcp:1",
                     "timestamp.to_day:2024-01-01", "span.self_time:1"):
            self.assertEqual(tr("count()", cond).status, "manual", cond)

    def test_group_logs_by_severity_is_approximated(self):
        t = tr("count()", columns=["severity"], event_types=LOGS)
        self.assertEqual(t.status, "approximated", t.notes)
        self.assertEqual(t.query.group_by, ("otel.log.severity.range",))
        self.assertTrue(any("severity range" in n for n in t.notes), t.notes)

    def test_unit_suffix_kib_and_length_bytes_keys(self):
        for cond in ("cache.item_size:10kib", "http.request.body.length:5kb", "payload.bytes:5kb"):
            t = tr("count()", cond)
            self.assertEqual((t.status, t.query), ("manual", None), cond)


if __name__ == "__main__":
    unittest.main()
