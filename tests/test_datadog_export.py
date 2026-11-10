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

from dart.sources.sentry import LOCK_FILE as SENTRY_LOCK, STAGING_PREFIX as SENTRY_STAGING

from test_sentry_export import FakeClient as FakeSentry


def tree(root):
    """Every entry under `root`: file bytes, ("dir",) or ("link", target); symlinks are not followed."""
    out = {}
    for d, dirs, fs in os.walk(root):
        for n in dirs + fs:
            path = os.path.join(d, n)
            rel = os.path.relpath(path, root).replace(os.sep, "/")
            if os.path.islink(path):
                out[rel] = ("link", os.readlink(path))
            elif os.path.isdir(path):
                out[rel] = ("dir",)
            else:
                with open(path, "rb") as f:
                    out[rel] = f.read()
    return out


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
        return self._call("metric_metadata", {"type": "gauge", "unit": "percent"})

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
        before = tree(self.out)
        fake = FakeDatadog()
        with self.assertRaisesRegex(ValueError, pattern) as cm:
            self.export_datadog(fake)
        self.assertIn("--out", str(cm.exception))
        self.assertEqual(tree(self.out), before)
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

    def test_refuses_an_export_json_that_is_a_directory(self):
        os.makedirs(os.path.join(self.out, "export.json"))
        self.assert_refused_untouched("export.json is from source None")

    def test_refuses_while_a_sentry_export_holds_its_lock(self):
        self.write(SENTRY_LOCK, f"{os.getpid()}\n".encode())
        self.assert_refused_untouched(SENTRY_LOCK)

    def test_refuses_while_a_sentry_export_stages(self):
        self.write(SENTRY_STAGING + "abc/dashboards/12.json", b"{}")
        self.assert_refused_untouched(SENTRY_STAGING + "abc")

    def test_refuses_a_symlink_at_every_bundle_path_and_leaves_its_target_alone(self):
        # listed here, not imported: dropping a name from the source's list must fail this test
        for name in ("dashboards", "monitors.json", "metric-types.json", "metric-units.json", "synthetics"):
            with self.subTest(name=name):
                root = tempfile.mkdtemp(dir=self.tmp.name)
                self.out = os.path.join(root, "bundle")
                os.makedirs(self.out)
                if name.endswith(".json"):
                    victim = os.path.join(root, "victim.json")
                    with open(victim, "wb") as f:
                        f.write(b"[1]")
                    expected = b"[1]"
                else:
                    victim = os.path.join(root, "victim")
                    os.makedirs(victim)
                    with open(os.path.join(victim, "keep.json"), "wb") as f:
                        f.write(b"{}")
                    expected = {"keep.json": b"{}"}
                os.symlink(victim, os.path.join(self.out, name))
                self.assert_refused_untouched(f"{name} is a symlink")
                if isinstance(expected, bytes):
                    with open(victim, "rb") as f:
                        self.assertEqual(f.read(), expected)
                else:
                    self.assertEqual(tree(victim), expected)

    def test_refuses_a_dangling_symlink_export_json(self):
        os.makedirs(self.out)
        os.symlink(os.path.join(self.tmp.name, "missing.json"), os.path.join(self.out, "export.json"))
        self.assert_refused_untouched("export.json is from source None")

    def test_reexport_into_its_own_bundle_works(self):
        self.export_datadog(FakeDatadog(title="old"))
        self.export_datadog(FakeDatadog(title="new"))
        with open(os.path.join(self.out, "dashboards", "abc-111-aaa.json")) as f:
            self.assertEqual(json.load(f)["title"], "new")
        self.assertEqual(sorted(os.listdir(self.out)), [".dart-datadog-bundle", ".gitignore", "dashboards", "export.json",
                                                        "metric-types.json", "metric-units.json", "monitors.json", "synthetics"])

    def test_accepts_a_datadog_export_json(self):
        marker = b'{"version": 1, "source": "datadog", "filters": {}}'
        self.write("export.json", marker)
        self.export_datadog(FakeDatadog())
        written = tree(self.out)
        self.assertEqual(json.loads(written.pop("export.json")), {"version": 1, "source": "datadog", "filters": {}})
        self.assertEqual(sorted(written), [".dart-datadog-bundle", ".gitignore", "dashboards", "dashboards/abc-111-aaa.json", "metric-types.json",
                                           "metric-units.json", "monitors.json", "synthetics", "synthetics/aaa-bbb-001.json"])
        self.assertEqual(json.loads(written["dashboards/abc-111-aaa.json"])["id"], "abc-111-aaa")
        self.assertEqual(json.loads(written["metric-types.json"]), {"system.cpu.user": "gauge"})
        self.assertEqual(json.loads(written["metric-units.json"]), {"system.cpu.user": "percent"})


if __name__ == "__main__":
    unittest.main()
