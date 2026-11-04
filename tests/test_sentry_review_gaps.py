"""Sentry review leftovers: #22 (field mapping) and #24 (export test gaps, lock edge cases)."""
import os
import tempfile
import unittest
from unittest import mock

import requests

from dart.core import bundle
from dart.core.eventquery import build
from dart.sources.sentry.errors import SentryError

import test_sentry_export as sentry_export  # a module, so its TestCases are not collected twice
from test_sentry_export import FakeClient, snapshot
from test_sentry_query import LOGS, tr


class FieldMappingTest(unittest.TestCase):
    """#22"""

    def test_otel_status_code_spelling_is_a_documented_span_label(self):
        t = tr("count()", "!http.response.status_code:200")
        self.assertNotEqual(t.status, "manual", t.notes)
        self.assertIn('http_response_status_code!="200"', build(t.query, "5m").expr)

    def test_negated_service_name_is_allowed_on_logs_but_span_labels_are_not(self):
        t = tr("count()", "!service.name:checkout", event_types=LOGS)
        self.assertNotEqual(t.status, "manual", t.notes)
        self.assertIn('service_name!="checkout"', build(t.query, "5m").expr)
        self.assertEqual(tr("count()", "!http.route:/health", event_types=LOGS).status, "manual")
        self.assertNotEqual(tr("count()", "!http.route:/health").status, "manual")

    def test_platform_prefix_is_sentry_owned(self):
        t = tr("count()", "platform.name:python")
        self.assertEqual(t.status, "manual")
        self.assertIn("Sentry-owned", " ".join(t.notes))

    def test_documented_label_note(self):
        notes = " ".join(tr("count()", "http.route:/api").notes)
        self.assertIn("a label Dash0 documents on spans metrics", notes)
        self.assertNotIn("assumed", notes)
        self.assertIn("assumed", " ".join(tr("count()", "my.attr:1").notes))


class ExportGapsTest(unittest.TestCase):
    """#24 L1-L3, L7"""
    _base = sentry_export.ExportTest
    setUp, tearDown, export = _base.setUp, _base.tearDown, _base.export

    def test_l1_symlink_inside_dashboards_is_refused(self):
        self.export(FakeClient())
        victim = os.path.join(self.tmp.name, "victim.json")
        with open(victim, "w") as f:
            f.write("{}")
        os.symlink(victim, os.path.join(self.out, "dashboards", "99.json"))
        before = snapshot(self.out)
        with self.assertRaisesRegex(SentryError, "dashboards/99.json is a symlink"):
            self.export(FakeClient(stamp=2))
        self.assertEqual(snapshot(self.out), before)
        with open(victim) as f:
            self.assertEqual(f.read(), "{}")

    def test_l2_corrupt_or_unreadable_export_json_is_a_clear_refusal(self):
        os.makedirs(self.out, exist_ok=True)
        with open(os.path.join(self.out, "export.json"), "w") as f:
            f.write("{not json")
        with self.assertRaisesRegex(SentryError, "export.json is from source None"):
            self.export(FakeClient())
        os.remove(os.path.join(self.out, "export.json"))
        os.makedirs(os.path.join(self.out, "export.json"))   # a directory: no raw OSError
        with self.assertRaisesRegex(SentryError, "export.json is from source None"):
            self.export(FakeClient())

    def test_l3_users_empty_out_survives_a_failed_fetch(self):
        os.makedirs(self.out, exist_ok=True)
        with self.assertRaises(requests.HTTPError):
            self.export(FakeClient(fail="teams"))
        self.assertTrue(os.path.isdir(self.out))
        self.assertEqual(os.listdir(self.out), [])

    def test_l7_a_file_named_like_staging_is_left_alone(self):
        os.makedirs(self.out, exist_ok=True)
        stray = os.path.join(self.out, ".dart-sentry-staging-notes")
        with open(stray, "w") as f:
            f.write("mine")
        target = os.path.join(self.tmp.name, "elsewhere")
        os.makedirs(target)
        os.symlink(target, os.path.join(self.out, ".dart-sentry-staging-link"))
        self.export(FakeClient())
        with open(stray) as f:
            self.assertEqual(f.read(), "mine")
        self.assertTrue(os.path.isdir(target))


class LockTest(unittest.TestCase):
    """#24 L4-L6"""

    def setUp(self):
        self.out = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, self.out)

    def test_l4_eperm_means_alive(self):
        with mock.patch("os.kill", side_effect=PermissionError):
            self.assertTrue(bundle._pid_alive(12345))
        with mock.patch("os.kill", side_effect=ProcessLookupError):
            self.assertEqual(bundle._pid_alive(12345), os.name != "posix")

    @unittest.skipIf(bundle.fcntl is None, "flock is POSIX-only")
    def test_l5_only_one_holder_and_release_is_idempotent(self):
        a = bundle.acquire_lock(self.out, "sentry")
        with self.assertRaisesRegex(bundle.LockError, f"pid {os.getpid()}"):
            bundle.acquire_lock(self.out, "sentry")
        os.remove(a.path)   # someone deleted the lock file: releasing must not raise
        a.release()
        a.release()
        b = bundle.acquire_lock(self.out, "sentry")
        b.release()
        self.assertFalse(os.path.exists(b.path))

    @unittest.skipIf(bundle.fcntl is None, "flock is POSIX-only")
    def test_l6_a_lock_file_without_pid_or_holder_does_not_block(self):
        for content in ("", str(os.getpid() + 999999), "garbage"):
            with self.subTest(content=content):
                with open(os.path.join(self.out, bundle.lock_file("sentry")), "w") as f:
                    f.write(content)   # what Ctrl-C after create, or a crashed holder, leaves
                lock = bundle.acquire_lock(self.out, "sentry")
                with open(lock.path) as f:
                    self.assertEqual(f.read(), str(os.getpid()))
                lock.release()


if __name__ == "__main__":
    unittest.main()
