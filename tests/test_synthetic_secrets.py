"""Basic-auth passwords from Datadog synthetic tests must never reach the generated files.

vlad-dash0/migration-tool#3, group 1.
"""
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from dd2dash0 import cli

PASSWORD = "Fixture-Pa55word-do-not-leak"


class SyntheticBasicAuthTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        bundle = os.path.join(cls.tmp.name, "bundle")
        os.makedirs(os.path.join(bundle, "synthetics"))
        test = {"public_id": "sec-001", "name": "Orders API with auth", "type": "api", "subtype": "http",
                "status": "live", "locations": ["aws:us-east-1"], "tags": [],
                "config": {"request": {"method": "GET", "url": "https://api.example.com/orders",
                                       "basicAuth": {"type": "web", "username": "svc-monitor", "password": PASSWORD}},
                           "assertions": [{"type": "statusCode", "operator": "is", "target": 200}]},
                "options": {"tick_every": 300}}
        with open(os.path.join(bundle, "synthetics", "sec-001.json"), "w") as f:
            json.dump(test, f)
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", bundle, "--out", cls.out])
        with open(os.path.join(cls.out, "migration-report.json")) as f:
            cls.entry = json.load(f)["synthetics"][0]

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_password_appears_in_no_generated_file(self):
        for root, _, files in os.walk(self.out):
            for name in files:
                with open(os.path.join(root, name), encoding="utf-8", errors="replace") as f:
                    self.assertNotIn(PASSWORD, f.read(), os.path.join(root, name))

    def test_yaml_keeps_username_blanks_password_and_disables_check(self):
        with open(os.path.join(self.out, "synthetic-checks", "orders-api-with-auth.yaml")) as f:
            doc = yaml.safe_load(f)
        auth = doc["spec"]["plugin"]["spec"]["request"]["basicAuthentication"]
        self.assertEqual(auth, {"username": "svc-monitor", "password": ""})
        self.assertFalse(doc["spec"]["enabled"])

    def test_report_flags_the_check(self):
        self.assertEqual(self.entry["status"], "approximated")
        self.assertTrue(any("synthetic_check_passwords" in n for n in self.entry["notes"]))

    def test_terraform_injects_password_from_sensitive_variable(self):
        tf = os.path.join(self.out, "terraform")
        with open(os.path.join(tf, "variables.tf")) as f:
            variables = f.read()
        self.assertIn('variable "synthetic_check_passwords"', variables)
        with open(os.path.join(tf, "synthetic_checks.tf")) as f:
            checks = f.read()
        self.assertIn("basic_auth = true", checks)
        self.assertIn("lookup(var.synthetic_check_passwords, each.key", checks)
        with open(os.path.join(tf, "terraform.tfvars.example")) as f:
            self.assertIn("orders_api_with_auth", f.read())


if __name__ == "__main__":
    unittest.main()
