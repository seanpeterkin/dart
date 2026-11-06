"""Prospect feedback 9 to 12: validation keeps dashboard variable defaults, compare windows and groups,
and Datadog personal / service access tokens."""
import os
import unittest
from unittest import mock

from dart.core import validate
from dart.core.model import SourceError
from dart.core.report import _vbadge
from dart.sources.datadog import SOURCE, compare
from dart.sources.datadog.client import Datadog, auth_headers
from dart.sources.datadog.dashboards import DashboardConverter

from test_prospect_feedback import mapping


class VariableDefaultsTest(unittest.TestCase):
    """9: `$env` is validated with its default value, not dropped."""

    def test_dashboard_records_variable_matchers(self):
        conv = DashboardConverter(mapping(), {}, SOURCE.info)
        conv.convert({"id": "d", "title": "D", "layout_type": "ordered", "widgets": [], "template_variables": [
            {"name": "env", "prefix": "env", "default": "production"}, {"name": "svc", "prefix": "service"}]})
        self.assertEqual(conv.variable_matchers, {"env": 'deployment_environment_name="production"', "svc": None})

    def test_substituted_or_reported(self):
        expr = 'sum (rate({otel_metric_name="x", $env, $svc}[$__interval]))'
        variables = {"env": 'deployment_environment_name="production"', "svc": None}
        self.assertEqual(validate._for_validation(expr, variables),
                         'sum (rate({otel_metric_name="x", deployment_environment_name="production"}[5m]))')
        self.assertEqual(validate.unfiltered(expr, variables), ["$svc"])
        self.assertEqual(_vbadge({"result": "data", "without": ["$svc"]}), "· ✔ returns data (checked without $svc)")

    def test_validation_records_what_was_left_out(self):
        d0 = mock.Mock()
        d0.return_value.query.return_value = (True, 2, None)
        dash = [{"variables": {"env": 'e="p"'}, "widgets": [{"queries": [{"promql": '{otel_metric_name="x", $env, $svc}'}]}]}]
        with mock.patch.object(validate, "Dash0", d0), mock.patch("builtins.print"):
            results = validate.queries(dash, [])
        q = dash[0]["widgets"][0]["queries"][0]
        self.assertEqual(q["validate"], '{otel_metric_name="x", e="p"}')
        self.assertEqual(results[q["validate"]]["without"], ["$svc"])


class Response:
    def __init__(self, body):
        self.body = body

    def raise_for_status(self):
        pass

    def json(self):
        return self.body


class CompareTest(unittest.TestCase):
    """10 and 11."""

    def query(self, expr, tagg, win, series, now=1_700_000_123):
        dd = mock.Mock(base="https://api.datadoghq.com", h={})
        with mock.patch.object(compare.time, "time", return_value=now), \
                mock.patch.object(compare.requests, "get", return_value=Response({"series": series})) as get:
            out, end = compare._dd_metric(dd, expr, tagg, win)
        return out, end, get.call_args.kwargs["params"]

    def test_window_ends_at_the_last_minute(self):
        out, end, params = self.query("sum:x{*}", "avg", "1d", [{"scope": "*", "pointlist": [[0, 2.0], [1, 4.0]]}])
        self.assertEqual(end, 1_700_000_040)   # a minute before the last minute (Datadog still ingests it), not midnight UTC
        self.assertEqual((params["from"], params["to"]), (end - 86400, end))
        self.assertTrue(params["query"].endswith(".rollup(avg, 60)"))
        self.assertEqual(out, {"*": 3.0})

    def test_time_aggregation(self):
        pts = [[0, 1.0], [1, None], [2, 5.0], [3, 3.0]]
        for tagg, want in (("sum", 9.0), ("min", 1.0), ("max", 5.0), ("last", 3.0), ("avg", 3.0)):
            out, _, params = self.query("sum:x{*}", tagg, "6h", [{"scope": "*", "pointlist": pts}])
            self.assertEqual(out["*"], want, tagg)
        _, _, params = self.query("sum:x{*}", "sum", "1w", [])
        self.assertTrue(params["query"].endswith(".rollup(sum, 300)"))

    def test_wildcard_filter_is_not_a_group_value(self):
        series = [{"scope": "groupid:housekeeping--a,groupid:housekeeping--*", "tag_set": ["groupid:housekeeping--a"],
                   "pointlist": [[0, 1.0]]},
                  {"scope": "groupid:housekeeping--b,groupid:housekeeping--*", "pointlist": [[0, 2.0]]}]
        out, _, _ = self.query("sum:x{groupid:housekeeping--*} by {groupid}", "max", "5m", series)
        self.assertEqual(out, {"housekeeping--a": 1.0, "housekeeping--b": 2.0})

    def test_single_datadog_series_compares_with_all_dash0_groups(self):
        self.assertEqual(compare._collapse([1.0, 2.0, 3.0], compare._space_agg("sum:x{a:b*}")), 6.0)
        self.assertEqual(compare._collapse([1.0, 3.0], compare._space_agg("x{a:b*}")), 2.0)


class TokenAuthTest(unittest.TestCase):
    """12: personal and service access tokens."""

    def test_access_token_is_a_bearer_token(self):
        with mock.patch.dict(os.environ, {"DD_ACCESS_TOKEN": "tok", "DD_API_KEY": "", "DD_APP_KEY": ""}):
            self.assertEqual(auth_headers(), {"Authorization": "Bearer tok"})
            self.assertEqual(Datadog(site="datadoghq.eu").h, {"Authorization": "Bearer tok"})

    def test_keys_still_work_and_missing_credentials_are_clear(self):
        with mock.patch.dict(os.environ, {"DD_API_KEY": "a", "DD_APP_KEY": "b"}, clear=True):
            self.assertEqual(auth_headers(), {"DD-API-KEY": "a", "DD-APPLICATION-KEY": "b"})
        with mock.patch.dict(os.environ, {}, clear=True), self.assertRaisesRegex(SourceError, "DD_ACCESS_TOKEN"):
            auth_headers()


if __name__ == "__main__":
    unittest.main()
