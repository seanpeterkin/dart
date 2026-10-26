"""Datadog export refuses an --out that holds another source's bundle (seanpeterkin/dart#25).

A FakeDatadog stands in for dart.sources.datadog.client.Datadog; a real Sentry export (with the Sentry
FakeClient) provides the bundle that must survive.
"""
import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from dart.sources.datadog import SOURCE as DATADOG
from dart.sources.sentry import SOURCE as SENTRY

from test_sentry_export import FakeClient as FakeSentry, snapshot


class FakeDatadog:
    """Canned Datadog; every API call is recorded in `calls`."""

    def __init__(self, title="Checkout"):
        self.title = title
        self.calls = []

    def _call(self, name, value):
        self.calls.append(name)
        return value

    def dashboards(self):
        return self._call("dashboards", [{"id": "abc-111-aaa", "title": self.title}])

    def dashboard(self, did):
        return self._call("dashboard", {"id": did, "title": self.title, "layout_type": "ordered", "widgets": []})

    def monitors(self, tags=None):
        return self._call("monitors", [{"id": 1, "name": "cpu", "query": "avg(last_5m):avg:system.cpu.user{*} > 90"}])

    def metric_metadata(self, name):
        return self._call("metric_metadata", {"type": "gauge"})

    def synthetic_tests(self):
        return self._call("synthetic_tests", [{"public_id": "aaa-bbb-001", "name": "home", "type": "dns"}])

    def synthetic_test(self, test):
        return self._call("synthetic_test", test)


def parse(source, *argv):
    p = argparse.ArgumentParser()
    source.add_export_args(p)
    return p.parse_args(list(argv))


class DatadogExportOwnershipTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "bundle")

    def tearDown(self):
        self.tmp.cleanup()

    def export_datadog(self, fake):
        with mock.patch("dart.sources.datadog.client.Datadog", return_value=fake), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            DATADOG.export(parse(DATADOG), self.out)

    def export_sentry(self):
        with mock.patch("dart.sources.sentry.client.Sentry", return_value=FakeSentry()), \
                redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
            SENTRY.export(parse(SENTRY), self.out)

    def write(self, name, data):
        path = os.path.join(self.out, name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "wb") as f:
            f.write(data)

    def assert_refused_untouched(self, pattern):
        before = snapshot(self.out)
        fake = FakeDatadog()
        with self.assertRaisesRegex(ValueError, pattern) as cm:
            self.export_datadog(fake)
        self.assertIn("--out", str(cm.exception))
        self.assertEqual(snapshot(self.out), before)
        self.assertEqual(fake.calls, [])

    def test_refuses_a_sentry_bundle_and_leaves_it_byte_identical(self):
        self.export_sentry()
        self.assertTrue(os.path.isfile(os.path.join(self.out, "dashboards", "12.json")))
        self.assert_refused_untouched("sentry")

    def test_refuses_an_incomplete_sentry_bundle_by_its_marker(self):
        self.export_sentry()
        os.remove(os.path.join(self.out, "export.json"))   # what an interrupted Sentry publish leaves
        self.assert_refused_untouched("sentry")

    def test_sentry_marker_refuses_even_beside_a_datadog_export_json(self):
        self.write("export.json", b'{"version": 1, "source": "datadog", "filters": {}}')
        self.write(".dart-sentry-bundle", b"sentry\n")
        self.assert_refused_untouched("sentry")

    def test_refuses_an_export_json_naming_no_source(self):
        self.write("export.json", b'{"version": 1}')
        self.assert_refused_untouched("None")

    def test_refuses_another_sources_export_json(self):
        self.write("export.json", b'{"version": 1, "source": "newrelic", "filters": {}}')
        self.assert_refused_untouched("newrelic")

    def test_refuses_an_unreadable_export_json(self):
        self.write("export.json", b"not json")
        self.assert_refused_untouched("export.json")

    def test_reexport_into_its_own_bundle_works(self):
        self.export_datadog(FakeDatadog(title="old"))
        self.export_datadog(FakeDatadog(title="new"))
        with open(os.path.join(self.out, "dashboards", "abc-111-aaa.json")) as f:
            self.assertEqual(json.load(f)["title"], "new")
        self.assertEqual(sorted(os.listdir(self.out)), ["dashboards", "metric-types.json", "monitors.json",
                                                        "synthetics"])

    def test_accepts_a_datadog_export_json(self):
        self.write("export.json", b'{"version": 1, "source": "datadog", "filters": {}}')
        fake = FakeDatadog()
        self.export_datadog(fake)
        self.assertIn("dashboards", fake.calls)


if __name__ == "__main__":
    unittest.main()
