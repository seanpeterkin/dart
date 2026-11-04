"""Sentry export writes a deterministic, minimised bundle in which absence stays distinct from empty.

seanpeterkin/dart#14, phase A. A FakeClient stands in for dart.sources.sentry.client.Sentry.
"""
import argparse
import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import requests

from dart.core import bundle as core_bundle

from dart.sources.sentry import SOURCE
from dart.sources.sentry.errors import SentryError

MEMBERS = [
    {"id": "m2", "email": "zoe@example.com", "name": "Zoe", "role": "member", "teams": ["web", "backend"],
     "user": {"id": "12", "name": "Zoe", "email": "zoe@example.com"}},
    {"id": "m1", "email": "ann@example.com", "name": "Ann", "role": "owner", "teams": ["backend"],
     "user": {"id": "5", "name": "Ann", "email": "ann@example.com"}},
    {"id": "m3", "email": "pending@example.com", "name": "pending", "role": "member", "teams": [], "user": None},
]


PERSON = {"id": "5", "name": "Ann", "email": "ann@example.com"}


def volatile(stamp):
    """Run-time state and people that Sentry returns next to the configuration; `stamp` varies per run."""
    return {"dateCreated": f"2026-01-0{stamp}T00:00:00Z", "dateUpdated": f"2026-02-0{stamp}T00:00:00Z",
            "createdBy": dict(PERSON), "owner": {"type": "user", "id": "5", "name": "Ann", "email": "ann@example.com"}}


TEAM_OWNER = {"type": "team", "id": "40", "name": "Backend"}
CHECK_IN = ("ok", "missed_checkin")   # per-run state of a cron environment


def cron(stamp):
    return {"id": "15", "name": "nightly", "type": "monitor_check_in_failure", "owner": dict(TEAM_OWNER),
            "dataSources": [{"id": "2", "type": "cron_monitor", "queryObj": {
                "status": "active", "config": {"schedule_type": "crontab", "schedule": "0 2 * * *"},
                "environments": [{"name": "prod", "status": CHECK_IN[stamp - 1], "isMuted": False,
                                  "lastCheckIn": f"2026-05-0{stamp}T02:00:00Z"}]}}]}


class FakeClient:
    """Canned Sentry; `fail` names a method that raises `error` (default: an HTTP 500) instead of answering."""

    def __init__(self, stamp=1, fail=None, error=None, **over):
        v = volatile(stamp)
        self.stamp, self.fail, self.error = stamp, fail, error
        self.data = {
            "dashboards": [{"id": "12", "title": "Checkout"}, {"id": "7", "title": "Backend overview"}],
            "detectors": [
                dict(v, id="10", name="b", type="metric_issue", openIssues=stamp,
                     latestGroup={"id": f"g{stamp}", "lastSeen": "2026-03-01T00:00:00Z"},
                     dataSources=[{"id": "1", "queryObj": {"snubaQuery": {"query": "", "dateCreated": "x"},
                                                           "lastCheckIn": f"t{stamp}"}}]),
                {"id": "9", "name": "a", "type": "error"}, cron(stamp)],
            "workflows": [dict(v, id="3", name="w3", lastTriggered=f"2026-04-0{stamp}T00:00:00Z",
                               triggers={"actions": [{"type": "slack", "status": "active"}]}),
                          {"id": "20", "name": "w20", "owner": dict(TEAM_OWNER)}],
            "projects": [{"id": "11", "slug": "web", "name": "Web", "platform": "javascript"},
                         {"id": "2", "slug": "backend", "name": "Backend", "platform": "python"}],
            "members": MEMBERS,
            "teams": [{"id": "8", "slug": "web", "name": "Web", "memberCount": 1},
                      {"id": "40", "slug": "backend", "name": "Backend", "memberCount": 2}],
        }
        self.data.update(over)
        self.project_args = []

    def _answer(self, name, value):
        if self.fail == name:
            raise (self.error or requests.HTTPError)(f"Sentry 500 on {name}")
        return value

    def dashboards(self):
        return self._answer("dashboards", self.data["dashboards"])

    def dashboard(self, did):
        return self._answer("dashboard", dict(
            volatile(self.stamp), id=did, title=f"dashboard {did}", lastVisited=f"v{self.stamp}",
            isFavorited=self.stamp == 1,
            widgets=[{"title": "w", "displayType": "line", "dateCreated": f"w{self.stamp}"}]))

    def detectors(self, project_ids=None):
        self.project_args.append(("detectors", project_ids))
        return self._answer("detectors", self.data["detectors"])

    def workflows(self, project_ids=None):
        self.project_args.append(("workflows", project_ids))
        return self._answer("workflows", self.data["workflows"])

    def projects(self):
        return self._answer("projects", self.data["projects"])

    def members(self):
        return self._answer("members", self.data["members"])

    def teams(self):
        return self._answer("teams", self.data["teams"])


def parse(*argv):
    p = argparse.ArgumentParser()
    SOURCE.add_export_args(p)
    return p.parse_args(list(argv))


def files(root):
    return {os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
            for d, _, fs in os.walk(root) for f in fs}


def snapshot(root):
    out = {}
    for name in files(root):
        with open(os.path.join(root, name), "rb") as f:
            out[name] = f.read()
    return out


class ExportTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.out = os.path.join(self.tmp.name, "bundle")

    def tearDown(self):
        self.tmp.cleanup()

    def export(self, fake, *argv):
        err = io.StringIO()
        try:
            with mock.patch("dart.sources.sentry.client.Sentry", return_value=fake), \
                    redirect_stdout(io.StringIO()), redirect_stderr(err):
                SOURCE.export(parse(*argv), self.out)
        finally:
            self.err = err.getvalue()
        return self.err

    def load(self, name):
        with open(os.path.join(self.out, name)) as f:
            return json.load(f)

    def test_bundle_files_and_numeric_sort(self):
        self.export(FakeClient())
        self.assertEqual(files(self.out), {"dashboards/7.json", "dashboards/12.json", "detectors.json",
                                           "workflows.json", "projects.json", "members.json", "teams.json",
                                           "export.json", ".dart-sentry-bundle"})
        self.assertEqual([d["id"] for d in self.load("detectors.json")], ["9", "10", "15"])
        self.assertEqual([d["id"] for d in self.load("workflows.json")], ["3", "20"])
        self.assertEqual([d["id"] for d in self.load("teams.json")], ["8", "40"])

    def test_non_decimal_digits_sort_as_text(self):
        from dart.sources.sentry import _id_key
        self.assertEqual(sorted(["²", "10", "9", "b"], key=_id_key), ["9", "10", "b", "²"])

    def test_non_numeric_ids_sort_after_numeric(self):
        self.export(FakeClient(detectors=[{"id": "b"}, {"id": "10"}, {"id": "a"}, {"id": 9}]))
        self.assertEqual([d["id"] for d in self.load("detectors.json")], [9, "10", "a", "b"])

    def test_members_minimised(self):
        self.export(FakeClient())
        self.assertEqual(self.load("members.json"), [
            {"email": "ann@example.com", "teams": ["backend"], "user_id": "5"},
            {"email": "zoe@example.com", "teams": ["backend", "web"], "user_id": "12"},
        ])
        with open(os.path.join(self.out, "members.json")) as f:
            raw = f.read()
        for leaked in ("Ann", "owner", "pending@example.com", "m1"):
            self.assertNotIn(leaked, raw)

    def test_member_without_team_list_keeps_absence(self):
        self.export(FakeClient(members=[{"email": "a@example.com", "user": {"id": "5"}}]))
        self.assertEqual(self.load("members.json"), [{"email": "a@example.com", "teams": None, "user_id": "5"}])

    def test_projects_and_teams_minimised(self):
        self.export(FakeClient())
        self.assertEqual(self.load("projects.json"), [{"id": "2", "slug": "backend"}, {"id": "11", "slug": "web"}])
        self.assertEqual(self.load("teams.json"), [{"id": "8", "name": "Web", "slug": "web"},
                                                   {"id": "40", "name": "Backend", "slug": "backend"}])

    def test_members_forbidden_writes_no_files(self):
        err = self.export(FakeClient(members=None))
        self.assertFalse(os.path.exists(os.path.join(self.out, "members.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "teams.json")))
        self.assertIn("member:read", err)

    def test_teams_forbidden_writes_no_files(self):
        err = self.export(FakeClient(teams=None))
        self.assertFalse(os.path.exists(os.path.join(self.out, "members.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "teams.json")))
        self.assertIn("team:read", err)

    def test_forbidden_removes_stale_files_from_earlier_export(self):
        self.export(FakeClient())
        self.export(FakeClient(members=None), "--no-detectors")
        self.assertEqual(files(self.out), {"dashboards/7.json", "dashboards/12.json", "projects.json",
                                           "export.json", ".dart-sentry-bundle"})

    def test_empty_members_is_written_as_empty(self):
        self.export(FakeClient(members=[]))
        self.assertEqual(self.load("members.json"), [])

    def test_bytes_are_deterministic(self):
        self.export(FakeClient(detectors=[{"type": "error", "id": "10", "name": "b"}, {"name": "a", "id": "9"}]))
        with open(os.path.join(self.out, "detectors.json"), "rb") as f:
            self.assertEqual(f.read(), b'[\n  {\n    "id": "9",\n    "name": "a"\n  },\n'
                                       b'  {\n    "id": "10",\n    "name": "b",\n    "type": "error"\n  }\n]\n')
        with open(os.path.join(self.out, "dashboards", "7.json"), "rb") as f:
            self.assertTrue(f.read().endswith(b"}\n"))

    def test_stale_dashboard_removed(self):
        self.export(FakeClient())
        self.export(FakeClient(dashboards=[{"id": "12", "title": "Checkout"}]))
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "dashboards"))), ["12.json"])
        self.assertEqual(os.listdir(self.tmp.name), ["bundle"])   # nothing written next to the bundle
        self.assertEqual(self.staging_dirs(), [])

    def test_dashboard_id_filter_warns_missing(self):
        err = self.export(FakeClient(), "--dashboard-id", "7,99", "--dashboard-id", "100")
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), ["7.json"])
        self.assertIn("99", err)
        self.assertIn("100", err)
        self.assertNotIn(" 7 ", err)

    def test_dashboard_filter_or_id(self):
        self.export(FakeClient(), "--dashboard-filter", "CHECK", "--dashboard-id", "7")
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "dashboards"))), ["12.json", "7.json"])

    def test_no_dashboards_writes_no_dashboard_dir(self):
        self.export(FakeClient())
        self.export(FakeClient(), "--no-dashboards")
        self.assertFalse(os.path.exists(os.path.join(self.out, "dashboards")))   # absent = not exported
        self.export(FakeClient(), "--no-dashboards")
        self.assertFalse(os.path.exists(os.path.join(self.out, "dashboards")))

    def test_zero_dashboards_is_an_empty_dir(self):
        self.export(FakeClient(dashboards=[]))
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), [])

    def test_unsafe_dashboard_id_refused_and_nothing_written(self):
        with self.assertRaises(SentryError):
            self.export(FakeClient(dashboards=[{"id": "7", "title": "ok"}, {"id": "../evil", "title": "x"}]))
        self.assertEqual(os.listdir(self.tmp.name), [])   # no bundle, no evil.json, no leftover temp dir

    def staging_dirs(self, root=None):
        return [n for n in os.listdir(root or self.out) if n.startswith(".dart-sentry-staging-")]

    def assert_failed_export_changes_nothing(self, exc, fake, *argv, around=None):
        self.export(FakeClient())
        before = snapshot(self.out)
        self.assertIn("export.json", before)
        with self.assertRaises(exc), (around or contextlib.nullcontext()):
            self.export(fake, *argv)
        self.assertEqual(snapshot(self.out), before)   # including the old export.json
        self.assertEqual(os.listdir(self.tmp.name), ["bundle"])
        self.assertEqual(self.staging_dirs(), [])

    def test_failed_fetch_leaves_previous_bundle_untouched(self):
        # changed data (stamp 2, no members) so that any write before the failure shows up in the snapshot
        changed = {"stamp": 2, "members": [], "dashboards": [{"id": "12", "title": "Checkout"}]}
        for method in ("projects", "dashboards", "dashboard", "detectors", "workflows", "members", "teams"):
            with self.subTest(fails=method):
                self.assert_failed_export_changes_nothing(requests.HTTPError, FakeClient(fail=method, **changed))
        with self.subTest(fails="dashboard id"):
            self.assert_failed_export_changes_nothing(
                SentryError, FakeClient(stamp=2, dashboards=[{"id": "../evil", "title": "x"}]), "--no-detectors")

    def test_keyboard_interrupt_from_client_leaves_nothing_behind(self):
        self.assert_failed_export_changes_nothing(
            KeyboardInterrupt, FakeClient(stamp=2, fail="teams", error=KeyboardInterrupt))

    def test_oserror_while_staging_leaves_previous_bundle_untouched(self):
        from dart import sources
        real, calls = sources.sentry._write_json, []

        def flaky(path, data):
            calls.append(path)
            if len(calls) == 4:
                raise OSError(28, "No space left on device")
            real(path, data)

        self.assert_failed_export_changes_nothing(OSError, FakeClient(stamp=2, members=[]),
                                                  around=mock.patch("dart.sources.sentry._write_json", flaky))
        self.assertEqual(len(calls), 4)

    def failing_replace(self, n, exc):
        """os.replace that raises `exc` on its n-th call (publishing is the only caller)."""
        real, calls = os.replace, []

        def flaky(src, dst):
            calls.append(dst)
            if len(calls) == n:
                raise exc
            return real(src, dst)

        return mock.patch("dart.sources.sentry.os.replace", flaky), calls

    def test_publish_deletes_export_json_first_for_every_flag_set(self):
        # the first move into `out` fails: whatever the flags, export.json must already be gone
        for flags in ((), ("--no-dashboards",), ("--no-detectors",), ("--project", "backend")):
            for exc, raised in ((OSError(5, "Input/output error"), OSError), (KeyboardInterrupt(), KeyboardInterrupt)):
                with self.subTest(flags=flags, exc=raised.__name__):
                    self.export(FakeClient())
                    patch, calls = self.failing_replace(1, exc)
                    with patch, self.assertRaises(raised):
                        self.export(FakeClient(stamp=2), *flags)
                    self.assertEqual(len(calls), 1)
                    self.assertFalse(os.path.exists(os.path.join(self.out, "export.json")))
                    self.assertEqual(self.staging_dirs(), [])
                    self.assertIn("INCOMPLETE", self.err)

    def test_failure_during_publish_marks_bundle_incomplete(self):
        self.export(FakeClient())
        patch, calls = self.failing_replace(6, OSError(5, "Input/output error"))
        with patch, self.assertRaises(OSError):
            self.export(FakeClient(stamp=2))
        self.assertEqual(len(calls), 6)
        self.assertFalse(os.path.exists(os.path.join(self.out, "export.json")))   # reads as incomplete
        self.assertEqual(self.staging_dirs(), [])
        self.assertIn("INCOMPLETE", self.err)
        self.export(FakeClient(stamp=2))                                          # a re-run recovers
        self.assertTrue(os.path.exists(os.path.join(self.out, "export.json")))

    def test_keyboard_interrupt_while_publishing_cleans_staging(self):
        self.export(FakeClient())
        patch, _ = self.failing_replace(2, KeyboardInterrupt())
        with patch, self.assertRaises(KeyboardInterrupt):
            self.export(FakeClient(stamp=2))
        self.assertFalse(os.path.exists(os.path.join(self.out, "export.json")))
        self.assertEqual(self.staging_dirs(), [])
        self.assertIn("INCOMPLETE", self.err)

    def test_leftover_staging_from_a_crash_is_cleaned(self):
        self.export(FakeClient())
        crashed = os.path.join(self.out, ".dart-sentry-staging-crashed")
        os.makedirs(os.path.join(crashed, "dashboards"))
        with open(os.path.join(crashed, "members.json"), "w") as f:
            f.write("[]")
        self.export(FakeClient())
        self.assertEqual(self.staging_dirs(), [])
        self.assertIn(".dart-sentry-staging-crashed", self.err)

    def test_unknown_files_are_left_alone_and_reexport_works(self):
        self.export(FakeClient())
        mine = {".DS_Store": b"x", "dashboards/.DS_Store": b"y", "dashboards/notes.txt": b"mine",
                "notes/todo.md": b"dir", ".staging-mine/keep.txt": b"generic prefix, not ours"}
        for name, data in mine.items():
            os.makedirs(os.path.dirname(os.path.join(self.out, name)), exist_ok=True)
            with open(os.path.join(self.out, name), "wb") as f:
                f.write(data)
        self.export(FakeClient(dashboards=[{"id": "12", "title": "Checkout"}]))
        after = snapshot(self.out)
        self.assertEqual({k: after.get(k) for k in mine}, mine)
        self.assertEqual(sorted(n for n in os.listdir(os.path.join(self.out, "dashboards")) if n.endswith(".json")),
                         ["12.json"])   # the stale 7.json is gone, our files only

    def test_no_dashboards_keeps_a_dashboards_dir_holding_unknown_files(self):
        self.export(FakeClient())
        with open(os.path.join(self.out, "dashboards", ".DS_Store"), "wb") as f:
            f.write(b"x")
        self.export(FakeClient(), "--no-dashboards")
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), [".DS_Store"])

    @unittest.skipUnless(hasattr(os, "symlink") and os.name == "posix", "needs POSIX symlinks")
    def test_symlinked_out_stays_a_symlink(self):
        target = os.path.join(self.tmp.name, "real")
        os.mkdir(target)
        os.symlink(target, self.out)
        self.export(FakeClient())
        self.export(FakeClient(stamp=2))
        self.assertTrue(os.path.islink(self.out))
        self.assertIn("export.json", files(target))
        self.assertEqual(sorted(os.listdir(self.tmp.name)), ["bundle", "real"])

    @unittest.skipUnless(os.name == "posix", "POSIX permissions")
    def test_out_mode_is_unchanged(self):
        os.mkdir(self.out)
        os.chmod(self.out, 0o751)
        self.export(FakeClient())
        self.export(FakeClient(stamp=2))
        self.assertEqual(os.stat(self.out).st_mode & 0o777, 0o751)

    # ---------------------------------------------------------------- whose directory is this?
    def write_tree(self, tree, root=None):
        for name, data in tree.items():
            path = os.path.join(root or self.out, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            with open(path, "wb") as f:
                f.write(data)

    def assert_refused_untouched(self, pattern, *argv):
        before = snapshot(self.out)
        with self.assertRaisesRegex(SentryError, pattern):
            self.export(FakeClient(), *argv)
        self.assertEqual(snapshot(self.out), before)
        self.assertEqual(self.staging_dirs(), [])

    def test_refuses_a_datadog_bundle_and_leaves_it_untouched(self):
        self.write_tree({"dashboards/abc-111-aaa.json": b'{"layout_type": "ordered"}', "monitors.json": b"[]",
                         "metric-types.json": b"{}", "synthetics/aaa-bbb-001.json": b"{}"})
        self.assert_refused_untouched("monitors.json")

    def test_refuses_each_foreign_marker(self):
        for name in ("monitors.json", "metric-types.json", "synthetics/x.json"):
            with self.subTest(name=name):
                self.tearDown()
                self.setUp()
                self.write_tree({name: b"{}"})
                self.assert_refused_untouched(name.split("/")[0])

    def test_refuses_another_sources_export_json(self):
        self.write_tree({"export.json": b'{"version": 1, "source": "datadog", "filters": {}}',
                         "dashboards/1.json": b"{}"})
        self.assert_refused_untouched("datadog")

    def test_refuses_dashboards_of_unknown_origin(self):
        self.write_tree({"dashboards/42.json": b"{}"})   # no export.json, no Sentry marker
        self.assert_refused_untouched("dashboards")

    def test_accepts_an_incomplete_sentry_bundle(self):
        self.export(FakeClient())
        os.remove(os.path.join(self.out, "export.json"))   # what an interrupted publish leaves
        self.export(FakeClient(dashboards=[{"id": "12", "title": "Checkout"}]))
        self.assertEqual(self.load("export.json")["source"], "sentry")
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), ["12.json"])

    def test_accepts_only_our_list_files_without_export_json(self):
        self.write_tree({"projects.json": b"[]", "members.json": b"[]"})
        self.export(FakeClient())
        self.assertEqual(self.load("export.json")["source"], "sentry")

    @unittest.skipUnless(os.name == "posix", "needs POSIX symlinks")
    def test_symlinked_bundle_file_refused_and_target_untouched(self):
        self.export(FakeClient())
        target = os.path.join(self.tmp.name, "my-members.json")
        self.write_tree({"my-members.json": b"mine"}, root=self.tmp.name)
        os.remove(os.path.join(self.out, "members.json"))
        os.symlink(target, os.path.join(self.out, "members.json"))
        with self.assertRaisesRegex(SentryError, "members.json"):
            self.export(FakeClient(members=None))   # 403: would otherwise remove members.json
        self.assertTrue(os.path.islink(os.path.join(self.out, "members.json")))
        with open(target, "rb") as f:
            self.assertEqual(f.read(), b"mine")

    @unittest.skipUnless(os.name == "posix", "needs POSIX symlinks")
    def test_symlinked_dashboards_dir_refused_and_target_untouched(self):
        self.export(FakeClient())
        target = os.path.join(self.tmp.name, "my-dashboards")
        self.write_tree({"old.json": b"mine"}, root=target)
        shutil.rmtree(os.path.join(self.out, "dashboards"))
        os.symlink(target, os.path.join(self.out, "dashboards"))
        with self.assertRaisesRegex(SentryError, "dashboards"):
            self.export(FakeClient(), "--no-dashboards")
        self.assertTrue(os.path.islink(os.path.join(self.out, "dashboards")))
        self.assertEqual(snapshot(target), {"old.json": b"mine"})

    # ---------------------------------------------------------------- one export at a time
    def lock_path(self):
        return os.path.join(self.out, ".dart-sentry-export.lock")

    def test_concurrent_export_fails_fast(self):
        self.export(FakeClient())
        before = snapshot(self.out)
        holder = core_bundle.acquire_lock(self.out, "sentry")   # a running export holds the lock
        fake = FakeClient()
        with self.assertRaisesRegex(core_bundle.LockError, re.escape(self.lock_path())):
            self.export(fake)
        self.assertEqual(fake.project_args, [])   # failed before fetching anything
        self.assertTrue(os.path.exists(self.lock_path()))
        holder.release()
        self.assertEqual(snapshot(self.out), before)

    @unittest.skipUnless(os.name == "posix", "PID probing is POSIX-only")
    def test_stale_lock_of_a_dead_process_is_removed(self):
        self.export(FakeClient())
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        with open(self.lock_path(), "w") as f:
            f.write(str(dead.pid))
        self.export(FakeClient(stamp=2))
        self.assertFalse(os.path.exists(self.lock_path()))
        self.assertIn("stale lock", self.err)

    def test_lock_released_after_success_and_failure(self):
        self.export(FakeClient())
        self.assertFalse(os.path.exists(self.lock_path()))
        with self.assertRaises(requests.HTTPError):
            self.export(FakeClient(fail="teams"))
        self.assertFalse(os.path.exists(self.lock_path()))

    # ---------------------------------------------------------------- durability
    @unittest.skipUnless(os.name == "posix", "directory fsync is POSIX-only")
    def test_published_files_and_directories_fsynced_before_export_json(self):
        events, real_fsync, real_replace = [], os.fsync, os.replace

        def fsync(fd):
            events.append(("fsync", os.fstat(fd).st_ino))
            return real_fsync(fd)

        def replace(src, dst):
            events.append(("replace", os.path.basename(dst)))
            return real_replace(src, dst)

        with mock.patch("dart.sources.sentry.os.fsync", fsync), \
                mock.patch("dart.sources.sentry.os.replace", replace):
            self.export(FakeClient())
        synced = [e[1] for e in events if e[0] == "fsync"]
        for name in files(self.out):   # os.replace keeps the inode, so staged fsyncs count
            self.assertIn(os.stat(os.path.join(self.out, name)).st_ino, synced, name)
        last = events.index(("replace", "export.json"))
        before_export = [e[1] for e in events[:last] if e[0] == "fsync"]
        self.assertIn(os.stat(self.out).st_ino, before_export)
        self.assertIn(os.stat(os.path.join(self.out, "dashboards")).st_ino, before_export)

    def test_volatile_fields_and_people_stripped(self):
        self.export(FakeClient())
        for name in ("detectors.json", "workflows.json", "dashboards/7.json"):
            with open(os.path.join(self.out, name)) as f:
                raw = f.read()
            for key in ("dateCreated", "dateUpdated", "createdBy", "latestGroup", "lastSeen",
                        "openIssues", "lastTriggered", "lastVisited", "isFavorited", "lastCheckIn",
                        "ann@example.com", '"Ann"'):
                self.assertNotIn(key, raw, f"{name}: {key}")
        det = self.load("detectors.json")[1]
        self.assertEqual(det["dataSources"], [{"id": "1", "queryObj": {"snubaQuery": {"query": ""}}}])
        self.assertEqual(self.load("dashboards/7.json")["widgets"], [{"displayType": "line", "title": "w"}])

    def test_user_owner_loses_identity_team_owner_kept(self):
        self.export(FakeClient())
        detectors, workflows = self.load("detectors.json"), self.load("workflows.json")
        self.assertEqual(detectors[1]["owner"], {"type": "user", "id": "5"})
        self.assertEqual(workflows[0]["owner"], {"type": "user", "id": "5"})
        self.assertEqual(self.load("dashboards/7.json")["owner"], {"type": "user", "id": "5"})
        self.assertEqual(detectors[2]["owner"], TEAM_OWNER)
        self.assertEqual(workflows[1]["owner"], TEAM_OWNER)

    def test_cron_environment_status_stripped_config_status_kept(self):
        self.export(FakeClient())
        query = self.load("detectors.json")[2]["dataSources"][0]["queryObj"]
        self.assertEqual(query["environments"], [{"isMuted": False, "name": "prod"}])
        self.assertEqual(query["status"], "active")   # monitor enabled/disabled: configuration
        self.assertEqual(self.load("workflows.json")[0]["triggers"],
                         {"actions": [{"status": "active", "type": "slack"}]})

    def test_unchanged_config_exports_byte_identical(self):
        self.export(FakeClient(stamp=1))
        first = snapshot(self.out)
        self.export(FakeClient(stamp=2))   # same configuration, different run-time state
        self.assertEqual(snapshot(self.out), first)

    def test_no_detectors_writes_neither_file(self):
        fake = FakeClient()
        self.export(fake, "--no-detectors")
        self.assertFalse(os.path.exists(os.path.join(self.out, "detectors.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "workflows.json")))
        self.assertEqual(fake.project_args, [])

    def test_project_slugs_resolved_to_ids(self):
        fake = FakeClient()
        self.export(fake, "--project", "web", "--project", "backend")
        self.assertEqual(fake.project_args, [("detectors", ["2", "11"]), ("workflows", ["2", "11"])])

    def test_unknown_project_slug_fails_and_writes_nothing(self):
        fake = FakeClient()
        with self.assertRaisesRegex(SentryError, "nope"):
            self.export(fake, "--project", "backend", "--project", "nope")
        self.assertEqual((fake.project_args, os.listdir(self.tmp.name)), ([], []))

    def test_export_json_records_filters(self):
        self.export(FakeClient())
        self.assertEqual(self.load("export.json"), {"version": 1, "source": "sentry", "filters": {}})
        self.export(FakeClient(), "--project", "web", "--project", "backend", "--dashboard-id", "12,7",
                    "--dashboard-filter", "Check", "--no-detectors")
        self.assertEqual(self.load("export.json"), {"version": 1, "source": "sentry", "filters": {
            "dashboard_filter": ["Check"], "dashboard_id": ["7", "12"], "no_detectors": True,
            "project": {"slugs": ["backend", "web"], "ids": ["2", "11"]}}})
        self.export(FakeClient(), "--no-dashboards")
        self.assertEqual(self.load("export.json"),
                         {"version": 1, "source": "sentry", "filters": {"no_dashboards": True}})

    def test_registered_and_cli_convert(self):
        """Phase C1 registers Sentry: `dart convert sentry` runs, with no SENTRY_* credentials needed."""
        from dart import sources
        from test_golden import run_convert
        self.assertIs(sources.SOURCES["sentry"], SOURCE)
        self.export(FakeClient())
        out = os.path.join(self.tmp.name, "converted")
        run_convert(self.out, out, source="sentry")
        with open(os.path.join(out, "migration-report.json")) as f:
            report = json.load(f)
        self.assertEqual(report["source"], "sentry")
        self.assertEqual(sorted(a["id"] for a in report["alerts"]), ["10", "15", "20", "3", "9"])


class CliExportErrorTest(unittest.TestCase):
    """`dart export sentry`: every failure a user can fix is one `dart: error:` line, never a traceback."""
    ENV = {"SENTRY_AUTH_TOKEN": "tok", "SENTRY_ORG": "acme", "SENTRY_BASE_URL": "https://de.sentry.io"}

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.out = os.path.join(self.tmp.name, "bundle")

    def fail_with(self, *argv, fake=None, session=None):
        """The SystemExit message of `dart export sentry --out <out> argv`, with a FakeClient or a FakeSession."""
        from dart import cli
        from dart.sources.sentry import client as sentry_client
        patches = [mock.patch.dict(os.environ, self.ENV, clear=True),
                   mock.patch.object(cli, "load_env", lambda *a, **k: None),
                   mock.patch.object(sentry_client, "BACKOFF", (0, 0, 0, 0))]
        if fake is not None:
            patches.append(mock.patch.object(sentry_client, "Sentry", return_value=fake))
        if session is not None:
            patches.append(mock.patch.object(sentry_client.requests, "Session", return_value=session))
        with contextlib.ExitStack() as stack:
            for p in patches:
                stack.enter_context(p)
            stack.enter_context(redirect_stdout(io.StringIO()))
            stack.enter_context(redirect_stderr(io.StringIO()))
            with self.assertRaises(SystemExit) as cm:
                cli.main(["export", "sentry", "--out", self.out, *argv])
        msg = str(cm.exception.code)
        self.assertTrue(msg.startswith("dart: error: "), msg)
        self.assertNotIn("\n", msg)
        return msg

    def test_unknown_project_slug(self):
        self.assertIn("no Sentry project with slug nope", self.fail_with("--project", "nope", fake=FakeClient()))

    def test_foreign_bundle_refused(self):
        os.makedirs(self.out)
        with open(os.path.join(self.out, ".dart-datadog-bundle"), "w") as f:
            f.write("datadog\n")
        self.assertIn("refusing to write a Sentry bundle", self.fail_with(fake=FakeClient()))

    def test_unsafe_dashboard_id(self):
        fake = FakeClient(dashboards=[{"id": "../evil", "title": "x"}])
        self.assertIn("unexpected Sentry dashboard id", self.fail_with(fake=fake))

    def test_busy_lock(self):
        os.makedirs(self.out)
        holder = core_bundle.acquire_lock(self.out, "sentry")
        self.addCleanup(holder.release)
        self.assertIn("another export", self.fail_with(fake=FakeClient()))

    def test_http_errors_name_status_and_hint(self):
        from test_sentry_client import FakeResponse, FakeSession
        cases = [(FakeSession(FakeResponse(401)), ("401", "SENTRY_AUTH_TOKEN is invalid or expired")),
                 (FakeSession(FakeResponse(403)), ("403", "lacks the project:read scope")),
                 (FakeSession(FakeResponse(500)), ("Sentry 500 on",)),
                 (FakeSession(*[FakeResponse(503) for _ in range(5)]), ("Sentry 503", "after 5 attempts"))]
        for session, needles in cases:
            with self.subTest(needles[0]):
                msg = self.fail_with(session=session)
                for n in needles:
                    self.assertIn(n, msg)
                self.assertNotIn("tok", msg.replace("token", ""))   # the token itself is never shown

    def test_unreachable_sentry(self):
        class Down:
            def get(self, url, **kw):
                raise requests.ConnectionError(f"Max retries exceeded with url: {url}")
        self.assertIn("cannot reach Sentry", self.fail_with(session=Down()))


if __name__ == "__main__":
    unittest.main()
