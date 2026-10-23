"""Sentry export writes a deterministic, minimised bundle in which absence stays distinct from empty.

seanpeterkin/dart#14, phase A. A FakeClient stands in for dart.sources.sentry.client.Sentry.
"""
import argparse
import contextlib
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import requests

from dart.sources.sentry import SOURCE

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
    """Canned Sentry; `fail` names a method that raises an HTTP 500 instead of answering."""

    def __init__(self, stamp=1, fail=None, **over):
        v = volatile(stamp)
        self.stamp, self.fail = stamp, fail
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
            raise requests.HTTPError(f"Sentry 500 on {name}")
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
        with mock.patch("dart.sources.sentry.client.Sentry", return_value=fake), \
                redirect_stdout(io.StringIO()), redirect_stderr(err):
            SOURCE.export(parse(*argv), self.out)
        return err.getvalue()

    def load(self, name):
        with open(os.path.join(self.out, name)) as f:
            return json.load(f)

    def test_bundle_files_and_numeric_sort(self):
        self.export(FakeClient())
        self.assertEqual(files(self.out), {"dashboards/7.json", "dashboards/12.json", "detectors.json",
                                           "workflows.json", "projects.json", "members.json", "teams.json",
                                           "export.json"})
        self.assertEqual([d["id"] for d in self.load("detectors.json")], ["9", "10", "15"])
        self.assertEqual([d["id"] for d in self.load("workflows.json")], ["3", "20"])
        self.assertEqual([d["id"] for d in self.load("teams.json")], ["8", "40"])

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
                                           "export.json"})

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
        self.assertEqual(os.listdir(self.tmp.name), ["bundle"])   # old bundle set aside, then removed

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
        with self.assertRaises(ValueError):
            self.export(FakeClient(dashboards=[{"id": "7", "title": "ok"}, {"id": "../evil", "title": "x"}]))
        self.assertEqual(os.listdir(self.tmp.name), [])   # no bundle, no evil.json, no leftover temp dir

    def assert_failed_export_changes_nothing(self, exc, fake, *argv, around=None):
        self.export(FakeClient())
        before = snapshot(self.out)
        with self.assertRaises(exc), (around or contextlib.nullcontext()):
            self.export(fake, *argv)
        self.assertEqual(snapshot(self.out), before)
        self.assertEqual(os.listdir(self.tmp.name), ["bundle"])   # no leftover temp or set-aside directory

    def test_failed_export_leaves_previous_bundle_untouched(self):
        # changed data (stamp 2, no members) so that any write before the failure shows up in the snapshot
        changed = {"stamp": 2, "members": [], "dashboards": [{"id": "12", "title": "Checkout"}]}
        for method in ("projects", "dashboards", "dashboard", "detectors", "workflows", "members", "teams"):
            with self.subTest(fails=method):
                self.assert_failed_export_changes_nothing(requests.HTTPError, FakeClient(fail=method, **changed))
        with self.subTest(fails="dashboard id"):
            self.assert_failed_export_changes_nothing(
                ValueError, FakeClient(stamp=2, dashboards=[{"id": "../evil", "title": "x"}]), "--no-detectors")

    def test_oserror_mid_write_leaves_previous_bundle_untouched(self):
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

    def test_refuses_to_replace_a_directory_that_is_not_a_bundle(self):
        os.makedirs(self.out)
        with open(os.path.join(self.out, "notes.txt"), "w") as f:
            f.write("mine")
        with self.assertRaisesRegex(ValueError, "notes.txt"):
            self.export(FakeClient())
        self.assertEqual(files(self.out), {"notes.txt"})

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
        with self.assertRaisesRegex(ValueError, "nope"):
            self.export(fake, "--project", "backend", "--project", "nope")
        self.assertEqual((fake.project_args, os.listdir(self.tmp.name)), ([], []))

    def test_export_json_records_filters(self):
        self.export(FakeClient())
        self.assertEqual(self.load("export.json"), {"version": 1, "filters": {}})
        self.export(FakeClient(), "--project", "web", "--project", "backend", "--dashboard-id", "12,7",
                    "--dashboard-filter", "Check", "--no-detectors")
        self.assertEqual(self.load("export.json"), {"version": 1, "filters": {
            "dashboard_filter": ["Check"], "dashboard_id": ["7", "12"], "no_detectors": True,
            "project": {"slugs": ["backend", "web"], "ids": ["2", "11"]}}})
        self.export(FakeClient(), "--no-dashboards")
        self.assertEqual(self.load("export.json"), {"version": 1, "filters": {"no_dashboards": True}})

    def test_convert_not_yet_available(self):
        with self.assertRaises(NotImplementedError):
            SOURCE.convert(argparse.Namespace(), self.out)

    def test_not_registered_yet(self):
        from dart import sources
        self.assertNotIn("sentry", sources.SOURCES)


if __name__ == "__main__":
    unittest.main()
