"""Vendor-neutral event query -> PromQL builder (dart.core.eventquery). seanpeterkin/dart#14, phase B."""
import unittest

import re

from dart.core.eventquery import Built, EventQuery, Filter, build, series_name_format
from dart.core.logs import BODY


def expr(q, window="5m", offset=""):
    return build(q, window, offset).expr


class CountAndGroupTest(unittest.TestCase):
    def test_count(self):
        b = build(EventQuery("spans", "count"), "5m")
        self.assertEqual(b, Built('sum (increase({otel_metric_name="dash0.spans"}[5m]))', (), "count"))

    def test_group_by_keeps_order(self):
        b = build(EventQuery("spans", "count", group_by=("service.name", "http.route")), "5m")
        self.assertEqual(b.expr, 'sum by (service_name, http_route) (increase({otel_metric_name="dash0.spans"}[5m]))')
        self.assertEqual(b.groups, ("service_name", "http_route"))

    def test_series_name_format(self):
        self.assertEqual(series_name_format(("service_name", "http_route")), "{{service_name}} · {{http_route}}")
        self.assertIsNone(series_name_format(()))


class DurationTest(unittest.TestCase):
    def test_quantile_uses_red_metric_in_seconds(self):
        b = build(EventQuery("spans", "quantile", field="duration", q=0.95), "5m")
        self.assertEqual(b.expr, 'histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red"}[5m])))')
        self.assertEqual(b.unit, "seconds")

    def test_average(self):
        b = build(EventQuery("spans", "avg", field="duration"), "5m")
        self.assertEqual(b.expr, 'histogram_avg(sum (rate({otel_metric_name="dash0.spans.red"}[5m])))')
        self.assertEqual(b.unit, "seconds")

    def test_sum(self):
        b = build(EventQuery("spans", "sum", field="duration"), "5m")
        self.assertEqual(b.expr, 'histogram_sum(sum (increase({otel_metric_name="dash0.spans.red"}[5m])))')
        self.assertEqual(b.unit, "seconds")


class ErrorRatioTest(unittest.TestCase):
    def test_numerator_is_denominator_set_plus_error(self):
        q = EventQuery("spans", "error_ratio", filters=(Filter("service.name", "is", ("checkout",)),),
                       group_by=("http.route",))
        b = build(q, "5m")
        self.assertEqual(
            b.expr,
            'sum by (http_route) (increase({otel_metric_name="dash0.spans", service_name="checkout", '
            'otel_span_status_code="ERROR"}[5m])) / sum by (http_route) (increase({otel_metric_name="dash0.spans", '
            'service_name="checkout"}[5m]))')
        self.assertEqual(b.unit, "ratio")
        self.assertEqual(b.groups, ("http_route",))


class FilterMatrixTest(unittest.TestCase):
    def m(self, *filters):
        e = expr(EventQuery("spans", "count", filters=tuple(filters)))
        return e[len('sum (increase({otel_metric_name="dash0.spans", '):-len("}[5m]))")]

    def test_matrix(self):
        self.assertEqual(self.m(Filter("k", "is", ("a",))), 'k="a"')
        self.assertEqual(self.m(Filter("k", "is_not", ("a",))), 'k!="a"')
        self.assertEqual(self.m(Filter("k", "is", ("check*",))), 'k=~"^(?:check.*)$"')
        # Sentry `k:*` is "has a value"; an absent label reads as "", so `=~".*"` would match everything
        self.assertEqual(self.m(Filter("k", "is", ("*",))), 'k!=""')
        self.assertEqual(self.m(Filter("k", "is_not", ("*",))), 'k=""')
        self.assertEqual(self.m(Filter("k", "is", ("a", "b"))), 'k=~"^(?:a|b)$"')
        self.assertEqual(self.m(Filter("k", "is_not", ("a", "b"))), 'k!~"^(?:a|b)$"')
        self.assertEqual(self.m(Filter("k.x", "exists")), 'k_x!=""')
        self.assertEqual(self.m(Filter("k.x", "not_exists")), 'k_x=""')
        self.assertEqual(self.m(Filter("k", "is", ('a"b',))), 'k="a\\"b"')

    def test_filters_keep_given_order(self):
        self.assertEqual(self.m(Filter("z", "is", ("1",)), Filter("a", "exists")), 'z="1", a!=""')

    def test_question_mark_is_literal(self):
        # only `*` is a wildcard in EventQuery; `?` must not become `.`
        self.assertEqual(self.m(Filter("url", "is", ("/a?b",))), 'url="/a?b"')
        self.assertEqual(self.m(Filter("url", "is", ("/a?b*",))), 'url=~"^(?:/a\\\\?b.*)$"')

    def test_log_body_contains(self):
        e = expr(EventQuery("logs", "count", filters=(Filter(BODY, "is", ("timeout",)),)))
        self.assertEqual(e, 'sum (increase({otel_metric_name="dash0.logs", otel_log_body=~"(?i)^(?:.*timeout.*)$"}[5m]))')


class RateOffsetSignalTest(unittest.TestCase):
    def test_rate_per_minute_and_second(self):
        b = build(EventQuery("spans", "rate", per=60), "5m")
        self.assertEqual(b.expr, '60 * sum (rate({otel_metric_name="dash0.spans"}[5m]))')
        self.assertEqual(b.unit, "per_minute")
        b = build(EventQuery("spans", "rate"), "5m")
        self.assertEqual(b.expr, 'sum (rate({otel_metric_name="dash0.spans"}[5m]))')
        self.assertEqual(b.unit, "per_second")

    def test_offset(self):
        self.assertIn("[1h] offset 1d", expr(EventQuery("spans", "count"), "1h", "1d"))
        e = expr(EventQuery("spans", "error_ratio"), "1h", "1d")
        self.assertEqual(e.count("[1h] offset 1d"), 2)

    def test_metric_per_signal(self):
        self.assertEqual(expr(EventQuery("span_events", "count")),
                         'sum (increase({otel_metric_name="dash0.span.events"}[5m]))')
        self.assertEqual(expr(EventQuery("logs", "count")), 'sum (increase({otel_metric_name="dash0.logs"}[5m]))')


class InvalidTest(unittest.TestCase):
    def test_value_errors(self):
        bad = [
            EventQuery("logs", "avg", field="duration"),
            EventQuery("spans", "avg", field="size"),
            EventQuery("spans", "avg"),
            EventQuery("spans", "count", field="duration"),
            EventQuery("spans", "quantile", field="duration"),
            EventQuery("spans", "quantile", field="duration", q=0),
            EventQuery("spans", "quantile", field="duration", q=1.5),
            EventQuery("logs", "error_ratio"),
            EventQuery("metrics", "count"),
            EventQuery("spans", "median"),
            EventQuery("spans", "rate", per=3600),
            EventQuery("spans", "count", filters=(Filter("k", "is"),)),
            EventQuery("spans", "count", filters=(Filter("k", "exists", ("a",)),)),
            EventQuery("spans", "count", filters=(Filter("k", "like", ("a",)),)),
            EventQuery("spans", "count", filters=(Filter(BODY, "is", ("a",)),)),
            EventQuery("logs", "count", filters=(Filter(BODY, "is", ("a", "b")),)),
        ]
        for q in bad:
            with self.assertRaises(ValueError, msg=repr(q)):
                build(q, "5m")

    def test_never_emits_vector(self):
        valid = [EventQuery(s, f) for s in ("spans", "span_events", "logs") for f in ("count", "rate")] + [
            EventQuery("spans", "error_ratio"), EventQuery("spans", "avg", field="duration"),
            EventQuery("spans", "sum", field="duration"), EventQuery("spans", "quantile", field="duration", q=1)]
        for q in valid:
            self.assertNotIn("vector(", expr(q), q)


class FillZeroTest(unittest.TestCase):
    """PR #20 review item 4: opt-in zero where Sentry shows 0; the default never emits vector()."""

    def test_ungrouped_count_and_rate(self):
        self.assertEqual(build(EventQuery("spans", "count"), "5m", fill_zero=True).expr,
                         '((sum (increase({otel_metric_name="dash0.spans"}[5m]))) or vector(0))')
        self.assertEqual(build(EventQuery("spans", "rate", per=60), "5m", fill_zero=True).expr,
                         '((60 * sum (rate({otel_metric_name="dash0.spans"}[5m]))) or vector(0))')

    def test_ratio_keeps_denominator_groups(self):
        b = build(EventQuery("spans", "error_ratio", group_by=("http.route",)), "5m", fill_zero=True)
        num = 'sum by (http_route) (increase({otel_metric_name="dash0.spans", otel_span_status_code="ERROR"}[5m]))'
        den = 'sum by (http_route) (increase({otel_metric_name="dash0.spans"}[5m]))'
        self.assertEqual(b.expr, f"({num} or {den} * 0) / {den}")
        self.assertNotIn("vector(", b.expr)

    def test_refuses_to_invent_groups_or_latency(self):
        for q in (EventQuery("spans", "count", group_by=("http.route",)),
                  EventQuery("spans", "rate", group_by=("http.route",)),
                  EventQuery("spans", "quantile", field="duration", q=0.5),
                  EventQuery("spans", "avg", field="duration")):
            with self.assertRaises(ValueError, msg=repr(q)):
                build(q, "5m", fill_zero=True)

    def test_default_unchanged(self):
        self.assertEqual(build(EventQuery("spans", "count"), "5m"),
                         build(EventQuery("spans", "count"), "5m", fill_zero=False))


class QuantilePrecisionTest(unittest.TestCase):
    """PR #20 review item 5: `:g` rounded quantiles to 6 significant digits."""

    def test_quantile_not_rounded(self):
        for q, text in ((0.9999999, "0.9999999"), (0.12345678, "0.12345678"), (0.95, "0.95"), (1.0, "1")):
            e = expr(EventQuery("spans", "quantile", field="duration", q=q))
            self.assertTrue(e.startswith(f"histogram_quantile({text}, "), e)


class LogBodyQuestionMarkTest(unittest.TestCase):
    """PR #20 review item 7: the BODY branch of the literal-`?` path."""

    def test_body_with_question_mark_stays_contains(self):
        e = expr(EventQuery("logs", "count", filters=(Filter(BODY, "is", ("a?b",)),)))
        self.assertEqual(e, 'sum (increase({otel_metric_name="dash0.logs", otel_log_body=~"(?i)^(?:.*a\\\\?b.*)$"}[5m]))')


def top_level(expr):
    """The text of `expr` outside every (), {}, [] and string literal."""
    out, depth, in_q, i = [], 0, False, 0
    while i < len(expr):
        c = expr[i]
        if in_q:
            if c == "\\":
                i += 1
            elif c == '"':
                in_q = False
        elif c == '"':
            in_q = True
        elif c in "({[":
            depth += 1
        elif c in ")}]":
            depth -= 1
        elif depth == 0:
            out.append(c)
        i += 1
    return "".join(out)


# PromQL binds comparisons tighter than and/unless/or; any of these (or a comparison) at the top level
# would leave an appended `< $__threshold` applying to part of the expression only
_LOOSER_THAN_COMPARISON = re.compile(r"\b(or|and|unless)\b|==|!=|<=|>=|<|>")


class ThresholdAppendTest(unittest.TestCase):
    """PR #20 re-review A: callers append ` <op> $__threshold`; it must compare the whole expression."""

    def check(self, q):
        e = build(q, "5m", fill_zero=True).expr
        rule = e + " < $__threshold"
        # the appended comparison is the only operator at the top level that binds as loosely as a comparison
        self.assertEqual([m.group(0) for m in _LOOSER_THAN_COMPARISON.finditer(top_level(rule))], ["<"], rule)
        return e

    def test_count_and_rate_wrapped_whole(self):
        for q in (EventQuery("spans", "count"), EventQuery("logs", "rate"), EventQuery("spans", "rate", per=60)):
            e = self.check(q)
            self.assertEqual(top_level(e), "", e)   # one outer pair of parentheses around everything
            self.assertTrue(e.endswith(" or vector(0))"), e)

    def test_ratio_threshold_applies_to_quotient(self):
        e = self.check(EventQuery("spans", "error_ratio", group_by=("http.route",)))
        self.assertIn(" / ", top_level(e), e)


if __name__ == "__main__":
    unittest.main()
