"""Tidy-ups. vlad-dash0/migration-tool#3, group 4."""
import io
import os
import tempfile
import unittest
import warnings
from contextlib import redirect_stdout

from dd2dash0 import cli
from dd2dash0.sources.datadog.dashboards import DashboardConverter
from dd2dash0.sources.datadog.mapping import Mapping
from dd2dash0.sources.datadog import SOURCE
from dd2dash0.sources.datadog.monitors import convert_message

M = Mapping()
DATADOG = SOURCE.info
SMOKE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fixtures", "smoke")


class UnsupportedDataSourceTest(unittest.TestCase):
    def test_rum_query_gets_one_clear_note_and_no_translation(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "timeseries", "title": "RUM sessions", "requests": [{
                "queries": [{"data_source": "rum", "name": "q", "query": "@type:session"}],
                "formulas": [{"formula": "q * 2"}], "response_format": "timeseries"}]}}]}
        _, widgets = DashboardConverter(M, {}, DATADOG).convert(dd)
        self.assertEqual(widgets[0]["notes"], ["`rum` data source not supported"])
        self.assertEqual(widgets[0]["queries"], [])
        self.assertEqual(widgets[0]["status"], "manual")

    def test_metric_formula_next_to_unsupported_source_still_translates(self):
        dd = {"id": "d", "title": "T", "layout_type": "ordered", "widgets": [{"definition": {
            "type": "timeseries", "title": "mixed", "requests": [{
                "queries": [{"data_source": "rum", "name": "r", "query": "x"},
                            {"data_source": "metrics", "name": "m", "query": "avg:system.load.1{*}"}],
                "formulas": [{"formula": "r"}, {"formula": "m"}], "response_format": "timeseries"}]}}]}
        _, widgets = DashboardConverter(M, {}, DATADOG).convert(dd)
        self.assertEqual(len(widgets[0]["queries"]), 1)
        self.assertIn("system.cpu.load_average.1m", widgets[0]["queries"][0]["promql"])


class ThresholdTemplateTest(unittest.TestCase):
    def test_threshold_uses_dash0_template(self):
        self.assertEqual(convert_message("above {{threshold}}", M), "above {{ $__threshold }}")
        self.assertEqual(convert_message("threshold {{threshold}}", M), "threshold {{ $__threshold }}")

    def test_warn_threshold_uses_the_known_value(self):
        self.assertEqual(convert_message("warn at {{warn_threshold}}", M, 250), "warn at 250")
        self.assertEqual(convert_message("warn at {{warn_threshold}}", M), "warn at the warning threshold")


class FileHandleTest(unittest.TestCase):
    def test_convert_closes_every_file(self):
        with tempfile.TemporaryDirectory() as tmp, warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always", ResourceWarning)
            with redirect_stdout(io.StringIO()):
                cli.main(["convert", "datadog", "--bundle", SMOKE, "--out", os.path.join(tmp, "out")])
        leaks = [w for w in caught if issubclass(w.category, ResourceWarning)]
        self.assertEqual(leaks, [], [str(w.message) for w in leaks])


if __name__ == "__main__":
    unittest.main()
