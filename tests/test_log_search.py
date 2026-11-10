"""Datadog log search translation. vlad-dash0/migration-tool#3, group 2."""
import unittest

from dart.sources.datadog import SOURCE
from dart.sources.datadog.dashboards import DashboardConverter
from dart.core import logs as core_logs
from dart.sources.datadog.monitors import MonitorConverter
from dart.sources.datadog.logs import logs_selector, logtable_filters, tokenize
from dart.sources.datadog.mapping import Mapping

M = Mapping()


class NegatedPhraseTest(unittest.TestCase):
    def test_negated_phrase_is_one_token(self):
        self.assertEqual(tokenize('service:web -"health check"'), ["service:web", '-"health check"'])
        self.assertEqual(tokenize('service:web NOT "health check"'), ["service:web", 'NOT "health check"'])

    def test_negated_phrase_excludes_the_whole_phrase(self):
        for q in ('service:web -"health check"', 'service:web NOT "health check"'):
            sel = logs_selector(q, M, [])
            self.assertIn('otel_log_body!~"(?i)^(?:.*health check.*)$"', sel, q)
            self.assertNotIn("=~", sel, q)  # no word may turn into a positive match

    def test_negated_phrase_in_log_table(self):
        self.assertEqual(logtable_filters('-"health check"', M, []),
                         [{"key": "otel.log.body", "operator": "does_not_contain", "value": "health check"}])


class PromqlEscapingTest(unittest.TestCase):
    """re.escape output such as `\\ ` and `\\.` is rejected by PromQL strings."""

    def test_no_invalid_escapes(self):
        for q in ('"order placed"', "@path:/api/v1.2/orders", "@path:/api/*/orders"):
            sel = logs_selector(q, M, [])
            self.assertNotIn("\\ ", sel, q)
            self.assertNotIn('\\."', sel, q)

    def test_regex_metacharacters_are_escaped_for_promql(self):
        self.assertIn('path=~"^(?:/api/v1\\\\.2/.*)$"', logs_selector("@path:/api/v1.2/*", M, []))


class LogTableWildcardTest(unittest.TestCase):
    def f(self, q):
        return logtable_filters(q, M, [])

    def test_trailing_wildcard_is_starts_with(self):
        self.assertEqual(self.f("@http.status_code:5*"),
                         [{"key": "http.status_code", "operator": "starts_with", "value": "5"}])

    def test_leading_wildcard_is_ends_with(self):
        self.assertEqual(self.f("@host:*.svc"), [{"key": "host.name", "operator": "ends_with", "value": ".svc"}])

    def test_both_sides_is_contains(self):
        self.assertEqual(self.f("@msg:*timeout*"), [{"key": "msg", "operator": "contains", "value": "timeout"}])

    def test_inner_wildcard_is_anchored_regex(self):
        self.assertEqual(self.f("@path:/api/*/orders"),
                         [{"key": "path", "operator": "matches", "value": "^(?:/api/.*/orders)$"}])

    def test_wildcard_list_is_regex_alternation(self):
        self.assertEqual(self.f("@http.status_code:(5* OR 4*)"),
                         [{"key": "http.status_code", "operator": "matches", "value": "^(?:5.*|4.*)$"}])

    def test_negated_wildcard(self):
        self.assertEqual(self.f("-@http.status_code:5*"),
                         [{"key": "http.status_code", "operator": "does_not_start_with", "value": "5"}])

    def test_plain_values_unchanged(self):
        self.assertEqual(self.f("service:web"), [{"key": "service.name", "operator": "is", "value": "web"}])
        self.assertEqual(self.f("@provider:(adyen OR stripe)"),
                         [{"key": "provider", "operator": "is_one_of", "values": ["adyen", "stripe"]}])

    def test_wildcard_never_passed_as_literal(self):
        for q in ("@a:5*", "@a:*x", "@a:(1* OR 2*)", "-@a:x*y"):
            for flt in self.f(q):
                self.assertNotIn("*", str(flt.get("values", "")), q)
                self.assertNotIn(flt["operator"], ("is", "is_one_of", "is_not", "is_not_one_of"), q)



class LogTableExistsAndQuestionMarkTest(unittest.TestCase):
    """Datadog `@a:*` is "has the attribute"; `?` is Datadog's single-character wildcard."""

    def f(self, q):
        return logtable_filters(q, M, [])

    def test_any_value_is_set(self):
        self.assertEqual(self.f("@payment.id:*"), [{"key": "payment.id", "operator": "is_set"}])
        self.assertEqual(self.f("-@payment.id:*"), [{"key": "payment.id", "operator": "is_not_set"}])

    def test_question_mark_is_a_single_character_wildcard(self):
        self.assertEqual(self.f("@region:eu?"), [{"key": "region", "operator": "matches", "value": "^(?:eu.)$"}])

    def test_wildcard_in_full_text_is_refused(self):
        for q in ("err*", "time?out"):
            with self.assertRaises(ValueError, msg=q):
                self.f(q)


class LogStreamRefusalTest(unittest.TestCase):
    def test_untranslatable_log_stream_is_manual_with_a_note(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "log_stream", "title": "errors", "query": "service:web err*"}}]}
        doc, widgets = DashboardConverter(M, {}, SOURCE.info).convert(dd)
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["kind"], "Markdown")
        self.assertEqual(widgets[0]["status"], "manual")
        self.assertTrue(any("err*" in n for n in widgets[0]["notes"]), widgets[0]["notes"])

    def test_plain_log_stream_still_translates(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "log_stream", "title": "errors", "query": "service:web @payment.id:*"}}]}
        doc, widgets = DashboardConverter(M, {}, SOURCE.info).convert(dd)
        panel = next(iter(doc["spec"]["panels"].values()))
        self.assertEqual(panel["spec"]["plugin"]["spec"]["filters"],
                         [{"key": "service.name", "operator": "is", "value": "web"},
                          {"key": "payment.id", "operator": "is_set"}])
        self.assertEqual(widgets[0]["status"], "translated")



class PromqlExistsAndBodyOrTest(unittest.TestCase):
    """Log counts and log monitors: `@a:*` and OR-ed full-text terms keep their meaning in PromQL."""

    def test_any_value_is_label_not_empty(self):
        # an absent label reads as "": `a=~".*"` would also match logs without the attribute
        self.assertEqual(logs_selector("@payment.id:*", M, []),
                         '{otel_metric_name="dash0.logs", payment_id!=""}')
        self.assertEqual(logs_selector("-@payment.id:*", M, []),
                         '{otel_metric_name="dash0.logs", payment_id=""}')

    def test_or_of_full_text_terms_keeps_every_term(self):
        self.assertEqual(logs_selector('"timeout" OR "refused"', M, []),
                         '{otel_metric_name="dash0.logs", otel_log_body=~"(?i)^(?:.*(?:timeout|refused).*)$"}')
        self.assertEqual(core_logs.promql_matchers([(core_logs.BODY, "is_not", ["a.b", "c*"])]),
                         ['otel_log_body!~"(?i)^(?:.*(?:a\\\\.b|c.*).*)$"'])

    def test_single_full_text_term_unchanged(self):
        self.assertEqual(logs_selector('"timeout"', M, []),
                         '{otel_metric_name="dash0.logs", otel_log_body=~"(?i)^(?:.*timeout.*)$"}')

    def test_log_monitor_rule_uses_the_exists_matcher(self):
        mon = {"id": 1, "name": "paid", "type": "log alert", "message": "", "tags": [],
               "query": 'logs("@payment.id:*").index("*").rollup("count").last("5m") > 1',
               "options": {"thresholds": {"critical": 1}}}
        doc, entry = MonitorConverter(M, {}, SOURCE.info).convert(mon)
        self.assertEqual(entry["promql"],
                         'sum (increase({otel_metric_name="dash0.logs", payment_id!=""}[5m])) > $__threshold')
        self.assertEqual(entry["status"], "translated")


if __name__ == "__main__":
    unittest.main()
