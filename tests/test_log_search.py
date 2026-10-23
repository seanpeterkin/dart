"""Datadog log search translation. vlad-dash0/migration-tool#3, group 2."""
import unittest

from dd2dash0.sources.datadog.logs import logs_selector, logtable_filters, tokenize
from dd2dash0.sources.datadog.mapping import Mapping

M = Mapping()


class NegatedPhraseTest(unittest.TestCase):
    def test_negated_phrase_is_one_token(self):
        self.assertEqual(tokenize('service:web -"health check"'), ["service:web", '-"health check"'])
        self.assertEqual(tokenize('service:web NOT "health check"'), ["service:web", 'NOT "health check"'])

    def test_negated_phrase_excludes_the_whole_phrase(self):
        for q in ('service:web -"health check"', 'service:web NOT "health check"'):
            sel = logs_selector(q, M, [])
            self.assertIn('otel_log_body!~"(?i).*health check.*"', sel, q)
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
        self.assertIn('path=~"/api/v1\\\\.2/.*"', logs_selector("@path:/api/v1.2/*", M, []))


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


if __name__ == "__main__":
    unittest.main()
