"""Sentry uptime detectors -> Dash0 synthetic checks (seanpeterkin/dart#14, phase C2).

Unit tests drive detectors.convert_detector with in-test detectors whose numbers are deliberately unequal
(interval, timeout, thresholds), so a value read from the wrong field shows. Convert-level tests run the
source over tests/fixtures/sentry.
"""
import copy
import io
import json
import os
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from dart import cli
from dart.core import synthetics as core
from dart.sources.sentry import SOURCE as SENTRY
from dart.sources.sentry import detectors, uptime
from dart.sources.sentry.options import SentryOptions

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sentry")
CTX = detectors.Ctx(SENTRY.info, SentryOptions(), [{"id": "1", "slug": "backend"}])
SECRET, API_KEY = "Bearer s3cr3t-unit", "k3y-unit-value"
FIXTURE_SECRETS = ("fixture-s3cr3t-do-not-leak", "fixture-apikey-do-not-leak")
DROP = object()


def cmp(c):
    return {"cmp": c}


def status_code(c, v):
    return {"op": "status_code_check", "operator": cmp(c), "value": v}


def json_path(path, c, value):
    return {"op": "json_path", "value": path, "operator": cmp(c), "operand": {"jsonpath_op": "literal", "value": value}}


def tree(op, *children):
    return {"root": {"op": op, "children": list(children)}}


def det(qo=None, config=None, **top):
    """The research example: POST with a JSON body, every minute, 5 s timeout, 3 failures to alert."""
    q = {"url": "https://api.example.com/checkout", "method": "POST", "intervalSeconds": 60, "timeoutMs": 5000,
         "headers": [["X-Trace", "dart"], ["Content-Type", "application/json"], ["Accept", "*/*"]],
         "body": '{"probe": true}', "traceSampling": True, "assertion": None}
    cfg = {"downtimeThreshold": 3, "recoveryThreshold": 1, "mode": 1, "environment": None}
    for d, over in ((q, qo), (cfg, config)):
        for k, v in (over or {}).items():
            d.pop(k, None) if v is DROP else d.__setitem__(k, v)
    out = {"id": "20", "name": "Checkout", "type": "uptime_domain_failure", "enabled": True, "config": cfg,
           "dataSources": [{"type": "uptime_subscription", "queryObj": q}]}
    for k, v in top.items():
        out.pop(k, None) if v is DROP else out.__setitem__(k, v)
    return out


def convert(d):
    kind, asset = detectors.convert_detector(d, CTX)
    assert kind == "synthetic_checks", kind
    return asset


def request(a):
    return a.doc["spec"]["plugin"]["spec"]["request"]


def critical(a):
    return a.doc["spec"]["plugin"]["spec"]["assertions"]["criticalAssertions"]


def notes(a):
    return " | ".join(a.report["notes"])


class UptimeRequestTest(unittest.TestCase):
    def test_research_example(self):
        a = convert(det())
        r = request(a)
        self.assertEqual(r["method"], "post")
        # the order Sentry sends them in, not sorted
        self.assertEqual([h["name"] for h in r["headers"]], ["X-Trace", "Content-Type", "Accept"])
        self.assertEqual(r["body"], {"kind": "json", "spec": {"content": '{"probe": true}'}})
        self.assertTrue(r["tracing"]["addTracingHeaders"])
        self.assertEqual(a.doc["spec"]["schedule"]["interval"], "1m")
        self.assertIn({"kind": "timing", "spec": {"type": "total", "operator": "lte", "value": "5000ms"}}, critical(a))
        self.assertEqual(a.doc["spec"]["schedule"]["locations"], [core.FALLBACK_LOCATION])
        self.assertEqual(a.report["status"], "approximated")
        self.assertIn("3 consecutive failures", notes(a))
        self.assertIn("regions", notes(a))
        self.assertTrue(a.doc["spec"]["enabled"])
        self.assertEqual(a.terraform, {"basic_auth": False, "live": True, "secret_headers": []})
        self.assertNotIn("secret_headers", a.report)
        self.assertEqual(a.report["dash0"], {"interval": "1m", "locations": [core.FALLBACK_LOCATION],
                                             "assertions": 3})

    def test_interval_and_timeout_come_from_their_own_fields(self):
        a = convert(det({"intervalSeconds": 300, "timeoutMs": 1234}))
        self.assertEqual(a.doc["spec"]["schedule"]["interval"], "5m")
        self.assertEqual([x["spec"]["value"] for x in critical(a) if x["kind"] == "timing"], ["1234ms"])

    def test_missing_timeout_adds_no_timing(self):
        a = convert(det({"timeoutMs": DROP}))
        self.assertFalse([x for x in critical(a) if x["kind"] == "timing"])
        self.assertIn("timeout not exported", notes(a))

    def test_body_kind_from_content_type(self):
        for headers, kind in (([["Content-Type", "application/json; charset=utf-8"]], "json"),
                              ([["content-type", "application/vnd.api+json"]], "json"),
                              ([["Content-Type", "text/plain"]], "raw"), ([], "raw")):
            self.assertEqual(request(convert(det({"headers": headers})))["body"]["kind"], kind, headers)

    def test_long_body_truncated_and_approximated(self):
        a = convert(det({"body": "x" * (core.MAX_BODY + 7), "assertion": tree("and", status_code("equals", 200))},
                        {"downtimeThreshold": 1}))
        self.assertEqual(len(request(a)["body"]["spec"]["content"]), core.MAX_BODY)
        self.assertIn("truncated", notes(a))
        self.assertEqual(a.report["status"], "approximated")

    def test_request_fields_missing_or_invalid_are_manual_without_doc(self):
        cases = {"url": ({"url": DROP}, "url missing"), "method": ({"method": DROP}, "method missing"),
                 "options": ({"method": "OPTIONS"}, "method OPTIONS not supported"),
                 "interval": ({"intervalSeconds": DROP}, "intervalSeconds missing"),
                 "zero": ({"intervalSeconds": 0}, "intervalSeconds 0 is not"),
                 "type": ({"intervalSeconds": "60"}, "`queryObj.intervalSeconds` is str"),
                 "headers": ({"headers": {"a": "b"}}, "`queryObj.headers` is dict"),
                 "pair": ({"headers": [["a"]]}, "headers[0]")}
        seen = set()
        for label, (over, note) in cases.items():
            a = convert(det(over))
            self.assertIsNone(a.doc, label)
            self.assertEqual(a.report["status"], "manual", label)
            self.assertIn(note, notes(a), label)
            seen.add(notes(a))
        self.assertEqual(len(seen), len(cases), "each absence or invalid value needs its own note")


class UptimeAssertionTest(unittest.TestCase):
    def test_and_tree(self):
        a = convert(det({"assertion": tree("and", status_code("equals", 200), json_path("$.status", "equals", "ok"))}))
        self.assertEqual(critical(a)[1:], [
            {"kind": "status_code", "spec": {"operator": "is", "value": "200"}},
            {"kind": "json_body", "spec": {"jsonPath": "$.status", "operator": "is", "value": "ok"}}])
        self.assertNotIn("2xx", notes(a))

    def test_operator_map(self):
        for c, o in (("equals", "is"), ("not_equal", "is_not"), ("less_than", "lt"), ("greater_than", "gt")):
            a = convert(det({"assertion": tree("and", status_code(c, 404))}))
            self.assertEqual(critical(a)[1:], [{"kind": "status_code", "spec": {"operator": o, "value": "404"}}], c)

    def test_nested_and_flattened_header_and_always(self):
        header = {"op": "header_check", "key_op": cmp("equals"), "key_operand": {"header_op": "literal", "value": "x-ok"},
                  "value_op": cmp("equals"), "value_operand": {"header_op": "literal", "value": "yes"}}
        a = convert(det({"assertion": tree("and", status_code("less_than", 500),
                                           {"op": "and", "children": [header, status_code("always", 200)]})}))
        self.assertEqual(critical(a)[1:], [
            {"kind": "status_code", "spec": {"operator": "lt", "value": "500"}},
            {"kind": "response_header", "spec": {"key": "x-ok", "operator": "is", "value": "yes"}}])
        self.assertIn("always passes dropped", notes(a))
        self.assertNotEqual(a.report["status"], "manual")

    def test_untranslatable_trees_are_manual_and_disabled(self):
        glob = {"op": "header_check", "key_op": cmp("equals"), "key_operand": {"header_op": "glob", "value": "x-*"},
                "value_op": cmp("equals"), "value_operand": {"header_op": "literal", "value": "y"}}
        cases = {"or": tree("or", status_code("equals", 200), status_code("equals", 204)),
                 "not": {"root": {"op": "not", "operand": status_code("equals", 500)}},
                 "unknown": tree("and", {"op": "body_regex", "value": "ok"}),
                 "never": tree("and", status_code("never", 200)),
                 "glob": tree("and", glob),
                 "json always": tree("and", json_path("$.a", "always", "x")),
                 "no root": {"op": "and", "children": []}}
        for label, t in cases.items():
            a = convert(det({"assertion": t}))
            self.assertEqual(a.report["status"], "manual", label)
            self.assertFalse(a.doc["spec"]["enabled"], label)
            self.assertFalse(a.terraform["live"], label)
            self.assertIn("created disabled", notes(a), label)

    def test_no_assertion_is_explicit_2xx(self):
        for over in ({"assertion": None}, {"assertion": DROP}):
            a = convert(det(over, {"downtimeThreshold": 1}))
            self.assertEqual(critical(a)[1:], [{"kind": "status_code", "spec": {"operator": "gte", "value": "200"}},
                                               {"kind": "status_code", "spec": {"operator": "lt", "value": "300"}}])
            self.assertEqual(a.report["status"], "approximated")
            self.assertIn(uptime.DEFAULT_NOTE, a.report["notes"])


class UptimeSecretTest(unittest.TestCase):
    def test_secret_header_blanked_and_injected_by_terraform(self):
        """As for Datadog: blank in the YAML, disabled there, and live so Terraform enables it once
        var.synthetic_check_headers holds every header."""
        a = convert(det({"headers": [["Authorization", SECRET], ["X-Api-Key", API_KEY], ["Accept", "*/*"]],
                         "assertion": tree("and", status_code("equals", 200))}, {"downtimeThreshold": 1}))
        self.assertEqual(request(a)["headers"], [{"name": "Authorization", "value": ""},
                                                 {"name": "X-Api-Key", "value": ""},
                                                 {"name": "Accept", "value": "*/*"}])
        self.assertEqual(a.report["status"], "approximated")
        self.assertFalse(a.doc["spec"]["enabled"])
        self.assertEqual(a.terraform, {"basic_auth": False, "live": True,
                                       "secret_headers": ["Authorization", "X-Api-Key"]})
        self.assertEqual(a.report["secret_headers"], ["Authorization", "X-Api-Key"])
        self.assertIn(core.secret_headers_note(["Authorization", "X-Api-Key"]), a.report["notes"])
        dumped = yaml.safe_dump(a.doc) + json.dumps(a.report) + json.dumps(a.terraform)
        for s in (SECRET, "s3cr3t", API_KEY):
            self.assertNotIn(s, dumped)

    def test_secret_header_on_check_disabled_or_manual_stays_off(self):
        headers = {"headers": [["Authorization", SECRET]]}
        off = convert(det(headers, enabled=False))
        self.assertEqual((off.doc["spec"]["enabled"], off.terraform["live"]), (False, False))
        self.assertEqual(off.terraform["secret_headers"], ["Authorization"])
        manual = convert(det({**headers, "assertion": tree("or")}))
        self.assertEqual(manual.report["status"], "manual")
        self.assertEqual((manual.doc["spec"]["enabled"], manual.terraform["live"]), (False, False))

    def test_credential_in_url_or_body_writes_nothing(self):
        for over, where in (({"url": "https://api.example.com/x?api_key=hunter2"}, "the URL"),
                            ({"url": "https://bob:hunter2@api.example.com/x"}, "the URL"),
                            ({"body": '{"password": "hunter2"}'}, "the request body")):
            a = convert(det(over))
            self.assertIsNone(a.doc, over)
            self.assertEqual(a.report["status"], "manual")
            self.assertIn(where, notes(a))
            self.assertNotIn("hunter2", json.dumps(a.report))


class UptimeBehaviourTest(unittest.TestCase):
    def test_thresholds(self):
        a = convert(det(config={"downtimeThreshold": 1, "recoveryThreshold": 4}))
        self.assertIn("4 consecutive successes", notes(a))
        self.assertNotIn("consecutive failures", notes(a))
        a = convert(det(config={"downtimeThreshold": DROP}))
        self.assertIn("downtimeThreshold missing from export", notes(a))

    def test_mode(self):
        auto = convert(det(config={"mode": 3}))
        self.assertIs(auto.report.get("auto_detected"), True)
        self.assertIn("auto-detected by Sentry", notes(auto))
        manual = convert(det(config={"mode": 1}))
        self.assertNotIn("auto_detected", manual.report)
        self.assertNotIn("mode", notes(manual))
        self.assertEqual(auto.report["status"], manual.report["status"])
        self.assertIn("mode 2", notes(convert(det(config={"mode": 2}))))

    def test_environment_noted(self):
        self.assertIn("environment `prod`", notes(convert(det(config={"environment": "prod"}))))

    def test_enabled(self):
        off = convert(det(config={"downtimeThreshold": 1}, enabled=False))
        self.assertFalse(off.doc["spec"]["enabled"])
        self.assertEqual(off.terraform, {"basic_auth": False, "live": False, "secret_headers": []})
        self.assertIn("disabled in Sentry", notes(off))
        self.assertEqual(off.report["status"], "approximated")   # the 2xx default and regions, not the flag
        missing = convert(det(enabled=DROP))
        self.assertFalse(missing.doc["spec"]["enabled"])
        self.assertIn("enabled state missing", notes(missing))

    def test_never_skipped(self):
        """G4: report.py words skipped synthetics as browser tests; Sentry must never emit it."""
        variants = [det(), det({"url": DROP}), det({"assertion": tree("or")}), det(enabled=False),
                    det({"headers": [["Cookie", "a=b"]]}), det({"assertion": tree("and", status_code("equals", 200))},
                                                               {"downtimeThreshold": 1})]
        with open(os.path.join(FIXTURE, "detectors.json")) as f:
            variants += [d for d in json.load(f) if d["type"] == "uptime_domain_failure"]
        statuses = {convert(copy.deepcopy(d)).report["status"] for d in variants}
        self.assertLessEqual(statuses, {"translated", "approximated", "manual"})
        self.assertLessEqual({"approximated", "manual"}, statuses, "the variants must reach both outcomes")


class UptimeConvertTest(unittest.TestCase):
    """The fixture through `dart convert sentry`: files, Terraform and report."""

    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "sentry", "--bundle", FIXTURE, "--out", cls.out])
        cls.files = {}
        for d, _, names in os.walk(cls.out):
            for n in names:
                with open(os.path.join(d, n), "rb") as f:
                    cls.files[os.path.relpath(os.path.join(d, n), cls.out)] = f.read()
        with open(os.path.join(cls.out, "migration-report.json")) as f:
            cls.report = json.load(f)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_no_secret_header_in_output(self):
        for rel, data in self.files.items():
            for s in FIXTURE_SECRETS:
                self.assertNotIn(s.encode(), data, rel)
        with open(os.path.join(FIXTURE, "detectors.json")) as f:
            self.assertIn(FIXTURE_SECRETS[0], f.read(), "the fixture must hold the secret this test looks for")

    def test_every_uptime_detector_reported(self):
        with open(os.path.join(FIXTURE, "detectors.json")) as f:
            want = sorted(d["id"] for d in json.load(f) if d["type"] == "uptime_domain_failure")
        self.assertEqual(sorted(e["id"] for e in self.report["synthetics"]), want)
        by_id = {e["id"]: e for e in self.report["synthetics"]}
        self.assertEqual({i: by_id[i]["status"] for i in want},
                         {"20": "approximated", "25": "approximated", "26": "approximated", "27": "manual",
                          "28": "approximated"})

    def test_yaml_and_terraform_enabled_state(self):
        enabled = {}
        for rel, data in self.files.items():
            if rel.startswith("synthetic-checks" + os.sep):
                doc = yaml.safe_load(data)
                enabled[doc["spec"]["labels"]["source_id"]] = doc["spec"]["enabled"]
        self.assertEqual(enabled, {"20": True, "25": True, "26": False, "27": False, "28": False})
        tf = self.files[os.path.join("terraform", "synthetic_checks.tf")].decode()
        self.assertEqual(tf.count("live = true"), 3)
        self.assertEqual(tf.count("live = false"), 2)
        self.assertEqual(tf.count('secret_headers = ["Authorization", "X-Api-Key"], live = true'), 1)
        tfvars = self.files[os.path.join("terraform", "terraform.tfvars.example")].decode()
        self.assertIn('"Authorization" = "..."', tfvars)
        self.assertIn('"X-Api-Key" = "..."', tfvars)


class CoreSyntheticsTest(unittest.TestCase):
    def test_redact_headers_keeps_order(self):
        headers, secret = core.redact_headers([("b", "1"), ("Cookie", "c"), ("a", "2")])
        self.assertEqual([h["name"] for h in headers], ["b", "Cookie", "a"])
        self.assertEqual((secret, headers[1]["value"]), (["Cookie"], ""))

    def test_body_kind(self):
        self.assertEqual([core.body_kind(c) for c in ("application/json", "Application/JSON; charset=utf-8",
                                                      "application/x-www-form-urlencoded", None, "text/csv")],
                         ["json", "json", "form", "raw", "raw"])


if __name__ == "__main__":
    unittest.main()
