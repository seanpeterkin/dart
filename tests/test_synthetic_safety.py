"""Synthetic test secrets, private locations and bundle placement: #26, #27, #29, #35."""
import io
import json
import os
import shutil
import subprocess  # nosec B404 - runs git on a temp repo
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

import yaml

from dart import cli
from dart.core import validate
from dart.sources.datadog import SOURCE, compare
from dart.sources.datadog.synthetics import SyntheticsConverter, redact_url

HEADER = "Bearer fixture-header-value"
QUERY = "fixture-query-value"
BODY = "fixture-body-value"


def http_test(pid, name, request, locations=("aws:us-east-1",), assertions=None):
    return {"public_id": pid, "name": name, "type": "api", "subtype": "http", "status": "live", "tags": [],
            "locations": list(locations), "message": "",
            "config": {"request": {"method": "GET", **request},
                       "assertions": assertions or [{"type": "statusCode", "operator": "is", "target": 200}]},
            "options": {"tick_every": 300}}


def convert(test):
    return SyntheticsConverter(SOURCE.info).convert(test)


class SecretsTest(unittest.TestCase):
    """#26: header, query and body credentials never reach a generated file."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        bundle = os.path.join(cls.tmp.name, "bundle")
        os.makedirs(os.path.join(bundle, "synthetics"))
        tests = [
            http_test("sec-h", "Header auth", {"url": "https://a.example.com/",
                                               "headers": {"Authorization": HEADER, "X-Api-Key": HEADER,
                                                           "Accept": "application/json"}}),
            http_test("sec-q", "Query auth", {"url": f"https://b.example.com/x?api_key={QUERY}&page=1"}),
            http_test("sec-b", "Body auth", {"method": "POST", "url": "https://c.example.com/login",
                                             "bodyType": "application/json",
                                             "body": json.dumps({"user": "svc", "token": BODY})}),
        ]
        for t in tests:
            with open(os.path.join(bundle, "synthetics", f"{t['public_id']}.json"), "w") as f:
                json.dump(t, f)
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", bundle, "--out", cls.out])
        with open(os.path.join(cls.out, "migration-report.json")) as f:
            cls.entries = {e["id"]: e for e in json.load(f)["synthetics"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_no_secret_in_any_generated_file(self):
        for root, _, files in os.walk(self.out):
            for name in files:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                    text = f.read()
                for secret in ("fixture-header-value", QUERY, BODY):
                    self.assertNotIn(secret, text, os.path.join(root, name))

    def test_header_check_is_disabled_and_names_the_variable(self):
        e = self.entries["sec-h"]
        self.assertEqual(e["status"], "approximated")
        self.assertEqual(e["secret_headers"], ["Authorization", "X-Api-Key"])
        self.assertTrue(any("synthetic_check_headers" in n for n in e["notes"]))
        with open(os.path.join(self.out, "synthetic-checks", e["file"])) as f:
            doc = yaml.safe_load(f)
        self.assertFalse(doc["spec"]["enabled"])
        headers = {h["name"]: h["value"] for h in doc["spec"]["plugin"]["spec"]["request"]["headers"]}
        self.assertEqual(headers, {"Authorization": "", "X-Api-Key": "", "Accept": "application/json"})

    def test_terraform_injects_headers_from_sensitive_variable(self):
        tf = os.path.join(self.out, "terraform")
        with open(os.path.join(tf, "variables.tf")) as f:
            block = f.read().split('variable "synthetic_check_headers" {', 1)[1].split("\n}\n", 1)[0]
        self.assertIn("type        = map(map(string))", block)
        self.assertIn("sensitive   = true", block)
        with open(os.path.join(tf, "synthetic_checks.tf")) as f:
            checks = f.read()
        self.assertIn('secret_headers = ["Authorization", "X-Api-Key"]', checks)
        self.assertIn("lookup(lookup(var.synthetic_check_headers, each.key, {}), h.name", checks)
        with open(os.path.join(tf, "terraform.tfvars.example")) as f:
            example = f.read()
        self.assertIn('#   "X-Api-Key" = "..."', example)

    def test_query_and_body_credentials_are_manual_with_no_yaml(self):
        for pid in ("sec-q", "sec-b"):
            e = self.entries[pid]
            self.assertEqual(e["status"], "manual", pid)
            self.assertNotIn("file", e, pid)
        self.assertEqual(self.entries["sec-q"]["url"], "https://b.example.com/x?api_key=REDACTED&page=1")

    def test_redact_url(self):
        self.assertEqual(redact_url("https://u:p@h.example.com/x"), ("https://REDACTED@h.example.com/x", True))
        self.assertEqual(redact_url("https://h.example.com/x?limit=1"), ("https://h.example.com/x?limit=1", False))
        self.assertEqual(redact_url("https://h.example.com/x?token={{ TOKEN }}")[1], False)

    def test_plain_headers_untouched(self):
        doc, e = convert(http_test("p", "Plain", {"url": "https://a.example.com/", "headers": {"Accept": "text/html"}}))
        self.assertEqual(e["status"], "translated")
        self.assertTrue(doc["spec"]["enabled"])


class PrivateLocationTest(unittest.TestCase):
    """#29: status and `enabled` come from explicit flags, not note text."""

    def test_all_private_is_manual_and_disabled(self):
        doc, e = convert(http_test("pl", "Internal", {"url": "https://internal.corp/health"}, ["pl:one", "pl:two"]))
        self.assertEqual(e["status"], "manual")
        self.assertTrue(e["private_only"])
        self.assertFalse(doc["spec"]["enabled"])
        self.assertFalse(e["live"])

    def test_partly_private_is_approximated_and_enabled(self):
        doc, e = convert(http_test("mx", "Mixed", {"url": "https://a.example.com/"}, ["pl:one", "aws:us-east-1"]))
        self.assertEqual(e["status"], "approximated")
        self.assertTrue(doc["spec"]["enabled"])
        self.assertEqual(doc["spec"]["schedule"]["locations"], ["us-north-virginia"])

    def test_dropped_assertion_is_manual_and_disabled(self):
        doc, e = convert(http_test("xp", "XPath", {"url": "https://a.example.com/"}, assertions=[
            {"type": "statusCode", "operator": "is", "target": 200},
            {"type": "body", "operator": "validatesXPath", "target": {"xPath": "/a", "operator": "is", "targetValue": "1"}}]))
        self.assertEqual(e["status"], "manual")
        self.assertFalse(doc["spec"]["enabled"])

    def test_unknown_location_is_approximated(self):
        doc, e = convert(http_test("uk", "Unknown", {"url": "https://a.example.com/"}, ["mars:olympus-1"]))
        self.assertEqual(e["status"], "approximated")


class BundlePlacementTest(unittest.TestCase):
    """#27: `git add <out>` after a migrate stages no bundle and no tfvars."""

    @unittest.skipUnless(shutil.which("git"), "needs git")
    def test_git_add_out_stages_no_secrets(self):
        with tempfile.TemporaryDirectory() as repo:
            out = os.path.join(repo, "dash0", "datadog")
            bundle = os.path.join(repo, "datadog-export")
            fixtures = os.path.join(os.path.dirname(__file__), "fixtures", "datadog")

            def fake_export(args, target):
                subprocess.run(["cp", "-R", fixtures, target], check=True)  # nosec B603 B607
                with open(os.path.join(target, ".gitignore"), "w") as f:
                    f.write("*\n")

            with mock.patch.object(SOURCE, "export", side_effect=fake_export), redirect_stdout(io.StringIO()):
                cli.main(["migrate", "datadog", "--out", out, "--bundle", bundle, "--dataset", "t"])
            self.assertTrue(os.path.isdir(bundle))
            self.assertFalse(os.path.exists(os.path.join(out, "datadog-export")))
            # what a user would add next to the output
            for name in ("terraform/terraform.tfvars", "terraform/.terraform/x", "terraform/terraform.tfstate",
                         "datadog-export/monitors.json"):
                os.makedirs(os.path.dirname(os.path.join(out, name)), exist_ok=True)
                with open(os.path.join(out, name), "w") as f:
                    f.write("secret\n")
            git = ["git", "-C", repo, "-c", "user.name=t", "-c", "user.email=t@example.com"]
            subprocess.run(git + ["init", "-q"], check=True)  # nosec B603 B607
            subprocess.run(git + ["add", "dash0", "datadog-export"], check=True)  # nosec B603 B607
            staged = subprocess.run(git + ["diff", "--cached", "--name-only"], check=True,  # nosec B603 B607
                                    capture_output=True, text=True).stdout.split()
        self.assertTrue(any(s.endswith(".yaml") for s in staged))
        self.assertIn("dash0/datadog/terraform/synthetic_checks.tf", staged)
        for s in staged:
            self.assertFalse(s.startswith("datadog-export/") or "/datadog-export/" in s, s)
            self.assertNotRegex(s, r"tfvars$|tfstate|\.terraform/")

    def test_existing_gitignore_is_kept(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            os.makedirs(out)
            with open(os.path.join(out, ".gitignore"), "w") as f:
                f.write("mine\n")
            bundle = os.path.join(os.path.dirname(__file__), "fixtures", "datadog-minimal")
            with redirect_stdout(io.StringIO()):
                cli.main(["convert", "datadog", "--bundle", bundle, "--out", out])
            with open(os.path.join(out, ".gitignore")) as f:
                self.assertEqual(f.read(), "mine\n")


class CompareErrorsTest(unittest.TestCase):
    """#35: Dash0 query errors are shown, and checks without their credentials are not test-run."""

    def test_query_error_is_raised(self):
        resp = mock.Mock(status_code=422)
        resp.json.return_value = {"status": "error", "errorType": "bad_data", "error": "parse error at char 3"}
        d0 = mock.Mock(base="https://api.example.com", h={}, dataset="d")
        with mock.patch.object(compare.requests, "post", return_value=resp), \
                self.assertRaisesRegex(RuntimeError, "parse error at char 3"):
            compare._d0(d0, "sum(x) > $__threshold")

    def test_compare_prints_the_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "migration-report.json")
            with open(path, "w") as f:
                json.dump({"alerts": [{"name": "A", "status": "translated", "type": "query alert",
                                       "query": "avg(last_5m):avg:x{*} > 1", "promql": "avg(x) > $__threshold"}]}, f)
            buf = io.StringIO()
            with mock.patch.object(compare, "Datadog"), mock.patch.object(compare, "Dash0"), \
                    mock.patch.object(compare, "_dd_metric", return_value=({}, 0)), \
                    mock.patch.object(compare, "_d0", side_effect=RuntimeError("Dash0 query failed: boom")), \
                    redirect_stdout(buf):
                compare.compare(path)
        self.assertIn("error: Dash0 query failed: boom", buf.getvalue())
        self.assertNotIn("no series", buf.getvalue())

    def test_checks_without_credentials_are_not_test_run(self):
        self.assertIn("password", validate.needs_credentials({"needs_password": True}))
        self.assertIn("headers", validate.needs_credentials({"secret_headers": ["Authorization"]}))
        self.assertIsNone(validate.needs_credentials({}))
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "migration-report.json")
            with open(path, "w") as f:
                json.dump({"synthetics": [{"name": "S", "id": "s-1", "file": "s.yaml", "needs_password": True}]}, f)
            dd, d0 = mock.Mock(), mock.Mock()
            dd.return_value.synthetic_results.return_value = []
            buf = io.StringIO()
            with mock.patch.object(compare, "Datadog", dd), mock.patch.object(compare, "Dash0", d0), redirect_stdout(buf):
                compare.compare_synthetics(path)
        d0.return_value.test_synthetic_check.assert_not_called()
        self.assertIn("not test-run: the basic-auth password", buf.getvalue())


if __name__ == "__main__":
    unittest.main()
