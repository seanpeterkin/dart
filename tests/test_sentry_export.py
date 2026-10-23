"""Sentry export writes a deterministic, minimised bundle in which absence stays distinct from empty.

seanpeterkin/dart#14, phase A. A FakeClient stands in for dart.sources.sentry.client.Sentry.
"""
import argparse
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from dart.sources.sentry import SOURCE

MEMBERS = [
    {"id": "m2", "email": "zoe@example.com", "name": "Zoe", "role": "member", "teams": ["web", "backend"],
     "user": {"id": "12", "name": "Zoe", "email": "zoe@example.com"}},
    {"id": "m1", "email": "ann@example.com", "name": "Ann", "role": "owner", "teams": ["backend"],
     "user": {"id": "5", "name": "Ann", "email": "ann@example.com"}},
    {"id": "m3", "email": "pending@example.com", "name": "pending", "role": "member", "teams": [], "user": None},
]


class FakeClient:
    def __init__(self, **over):
        self.data = {
            "dashboards": [{"id": "12", "title": "Checkout"}, {"id": "7", "title": "Backend overview"}],
            "detectors": [{"id": "10", "name": "b", "type": "metric_issue"}, {"id": "9", "name": "a", "type": "error"}],
            "workflows": [{"id": "3", "name": "w3"}, {"id": "20", "name": "w20"}],
            "projects": [{"id": "11", "slug": "web", "name": "Web", "platform": "javascript"},
                         {"id": "2", "slug": "backend", "name": "Backend", "platform": "python"}],
            "members": MEMBERS,
            "teams": [{"id": "8", "slug": "web", "name": "Web", "memberCount": 1},
                      {"id": "40", "slug": "backend", "name": "Backend", "memberCount": 2}],
        }
        self.data.update(over)
        self.project_args = []

    def dashboards(self):
        return self.data["dashboards"]

    def dashboard(self, did):
        return {"id": did, "title": f"dashboard {did}", "widgets": [{"title": "w", "displayType": "line"}]}

    def detectors(self, projects=None):
        self.project_args.append(("detectors", projects))
        return self.data["detectors"]

    def workflows(self, projects=None):
        self.project_args.append(("workflows", projects))
        return self.data["workflows"]

    def projects(self):
        return self.data["projects"]

    def members(self):
        return self.data["members"]

    def teams(self):
        return self.data["teams"]


def parse(*argv):
    p = argparse.ArgumentParser()
    SOURCE.add_export_args(p)
    return p.parse_args(list(argv))


def files(root):
    return {os.path.relpath(os.path.join(d, f), root).replace(os.sep, "/")
            for d, _, fs in os.walk(root) for f in fs}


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
                                           "workflows.json", "projects.json", "members.json", "teams.json"})
        self.assertEqual([d["id"] for d in self.load("detectors.json")], ["9", "10"])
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
        self.assertEqual(files(self.out), {"dashboards/7.json", "dashboards/12.json", "projects.json"})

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

    def test_dashboard_id_filter_warns_missing(self):
        err = self.export(FakeClient(), "--dashboard-id", "7,99", "--dashboard-id", "100")
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), ["7.json"])
        self.assertIn("99", err)
        self.assertIn("100", err)
        self.assertNotIn(" 7 ", err)

    def test_dashboard_filter_or_id(self):
        self.export(FakeClient(), "--dashboard-filter", "CHECK", "--dashboard-id", "7")
        self.assertEqual(sorted(os.listdir(os.path.join(self.out, "dashboards"))), ["12.json", "7.json"])

    def test_no_dashboards_leaves_empty_dir(self):
        self.export(FakeClient(), "--no-dashboards")
        self.assertEqual(os.listdir(os.path.join(self.out, "dashboards")), [])

    def test_unsafe_dashboard_id_refused(self):
        with self.assertRaises(ValueError):
            self.export(FakeClient(dashboards=[{"id": "../evil", "title": "x"}]))
        self.assertFalse(os.path.exists(os.path.join(self.tmp.name, "evil.json")))

    def test_no_detectors_writes_neither_file(self):
        fake = FakeClient()
        self.export(fake, "--no-detectors")
        self.assertFalse(os.path.exists(os.path.join(self.out, "detectors.json")))
        self.assertFalse(os.path.exists(os.path.join(self.out, "workflows.json")))
        self.assertEqual(fake.project_args, [])

    def test_project_args_passed_to_detectors_and_workflows(self):
        fake = FakeClient()
        self.export(fake, "--project", "backend", "--project", "web")
        self.assertEqual(fake.project_args, [("detectors", ["backend", "web"]), ("workflows", ["backend", "web"])])

    def test_convert_not_yet_available(self):
        with self.assertRaises(NotImplementedError):
            SOURCE.convert(argparse.Namespace(), self.out)

    def test_not_registered_yet(self):
        from dart import sources
        self.assertNotIn("sentry", sources.SOURCES)


if __name__ == "__main__":
    unittest.main()
