"""Credentials recognised by their value, not only by the header or parameter name (core.synthetics).

A header such as `X-Custom: Bearer ...` or a JWT in a URL must never reach a generated file, whichever
source it came from. Each source runs through `dart convert` on a bundle holding such checks.
"""
import base64
import copy
import io
import json
import os
import shutil
import tempfile
import unittest
from contextlib import redirect_stdout

import yaml

from dart import cli
from dart.core import synthetics as core
from dart.sources.datadog import synthetics as dd_synthetics

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
SENTRY_FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sentry")


def fake_jwt(sig):
    """A JWT-shaped fixture built at runtime, so no JWT literal sits in the source for secret scanners."""
    def part(doc):
        return base64.urlsafe_b64encode(json.dumps(doc, separators=(",", ":")).encode()).decode().rstrip("=")
    return f"{part({'alg': 'HS256'})}.{part({'sub': 'fixture'})}.{sig}"


BEARER = "fixture-bearer-do-not-leak"
LOWER = "fixture-lower-do-not-leak"
DRF = "fixture-drf-key-do-not-leak"
BASIC = "c3ZjOmZpeHR1cmUtYmFzaWMtcGFzcw=="   # svc:fixture-basic-pass
DIGEST = "6629fae49393a05397450978507c4ef1"
JWT = fake_jwt("fixture-jwt-sig-do-not-leak")
QUERY_JWT = fake_jwt("fixture-query-sig-do-not-leak")
PATH_JWT = fake_jwt("fixture-path-sig-do-not-leak")
USERINFO = "fixture-userinfo-pass-do-not-leak"
BODY_JWT = fake_jwt("fixture-body-sig-do-not-leak")
BODY_BEARER = "fixture-body-bearer-do-not-leak"
FORM_BASIC = "c3ZjOmZpeHR1cmUtZm9ybS1wYXNz"   # svc:fixture-form-pass (no padding, so form encoding keeps it)
RAW_TOKEN = "fixture-raw-token-do-not-leak"
FRAG_TOKEN = "fixture-fragment-token-do-not-leak"
FRAG_JWT = fake_jwt("fixture-fragment-sig-do-not-leak")
SECRETS = (BEARER, LOWER, DRF, BASIC, DIGEST, JWT, QUERY_JWT, PATH_JWT, USERINFO, BODY_JWT, BODY_BEARER,
           FORM_BASIC, RAW_TOKEN, FRAG_TOKEN, FRAG_JWT)

# (name, value): credentials only their value gives away; no name matches core.SECRET_NAME
VALUE_SECRETS = [("X-Custom", f"Bearer {BEARER}"), ("X-Lower", f"bearer {LOWER}"), ("X-Svc", f"Token {DRF}"),
                 ("X-Upstream", f"Basic {BASIC}"),
                 ("X-Proxy-Digest", f'Digest username="svc", realm="r", nonce="n", uri="/", response="{DIGEST}"'),
                 ("X-Id", JWT)]
# must stay as they are
PLAIN = [("Accept", "application/json"), ("User-Agent", "Bearer-Monitor/1.0"), ("Content-Type", "application/json"),
         ("X-Plan", "Basic tier")]
URLS = {"query": f"https://q.example.com/x?jwt={QUERY_JWT}&page=1",
        "path": f"https://p.example.com/hooks/{PATH_JWT}/ping",
        "userinfo": f"https://svc:{USERINFO}@u.example.com/health",
        "fragment": f"https://f.example.com/callback#access_token={FRAG_TOKEN}&state=1",
        "fragment-jwt": f"https://g.example.com/callback#{FRAG_JWT}"}
SHOWN = {"query": "https://q.example.com/x?jwt=REDACTED&page=1",
         "path": "https://p.example.com/hooks/REDACTED/ping",
         "userinfo": "https://REDACTED@u.example.com/health",
         "fragment": "https://f.example.com/callback#REDACTED",
         "fragment-jwt": "https://g.example.com/callback#REDACTED"}
# kind -> (body, content type): credentials only their value gives away; no field name matches _SECRET_FIELD
BODIES = {"body-jwt": (json.dumps({"assertion": BODY_JWT}), "application/json"),
          "body-bearer": (json.dumps({"upstream": f"Bearer {BODY_BEARER}"}), "application/json"),
          "body-form": (f"grant=client&upstream=Basic+{FORM_BASIC}", "application/x-www-form-urlencoded"),
          "body-raw": (f"Token {RAW_TOKEN}\n", "text/plain")}
# must be carried over as they are
PLAIN_BODY = json.dumps({"note": "Bearer of good news", "plan": "Basic tier"})
PLAIN_URL = "https://d.example.com/docs#section-2"


def walk(out):
    files = {}
    for d, _, names in os.walk(out):
        for n in names:
            with open(os.path.join(d, n), encoding="utf-8", errors="replace") as f:
                files[os.path.relpath(os.path.join(d, n), out)] = f.read()
    return files


def dd_test(pid, name, url, headers, body=None, body_type=None):
    test = {"public_id": pid, "name": name, "type": "api", "subtype": "http", "status": "live", "tags": [],
            "locations": ["aws:us-east-1"], "message": "",
            "config": {"request": {"method": "GET", "url": url, "headers": headers},
                       "assertions": [{"type": "statusCode", "operator": "is", "target": 200}]},
            "options": {"tick_every": 300}}
    if body is not None:
        test["config"]["request"].update(body=body, bodyType=body_type)
    return test


class Checks:
    """Shared assertions; subclasses set `out`, `entries` (report by id) and `ids` (kind -> id)."""

    def test_no_credential_value_in_any_generated_file(self):
        leaks = sorted((rel, s) for rel, text in self.files.items() for s in SECRETS if s in text)
        self.assertEqual(leaks, [])

    def test_value_detected_headers_are_blanked_and_injected(self):
        e = self.entries[self.ids["headers"]]
        want = sorted(n for n, _ in VALUE_SECRETS)
        self.assertEqual(sorted(e["secret_headers"]), want)
        self.assertEqual(e["status"], "approximated")
        self.assertIn(core.secret_headers_note(e["secret_headers"]), e["notes"])
        doc = yaml.safe_load(self.files[os.path.join("synthetic-checks", e["file"])])
        self.assertFalse(doc["spec"]["enabled"])
        headers = {h["name"]: h["value"] for h in doc["spec"]["plugin"]["spec"]["request"]["headers"]}
        self.assertEqual(headers, {**{n: "" for n, _ in VALUE_SECRETS}, **dict(PLAIN)})
        tf = self.files[os.path.join("terraform", "synthetic_checks.tf")]
        self.assertIn("secret_headers = [" + ", ".join(f'"{n}"' for n in e["secret_headers"]) + "]", tf)
        example = self.files[os.path.join("terraform", "terraform.tfvars.example")]
        for n in want:
            self.assertIn(f'#   "{n}" = "..."', example)

    def test_plain_headers_are_not_credentials(self):
        e = self.entries[self.ids["plain"]]
        self.assertNotIn("secret_headers", e)
        doc = yaml.safe_load(self.files[os.path.join("synthetic-checks", e["file"])])
        headers = {h["name"]: h["value"] for h in doc["spec"]["plugin"]["spec"]["request"]["headers"]}
        self.assertEqual(headers, dict(PLAIN))
        self.assertTrue(doc["spec"]["enabled"])

    def test_url_credentials_are_manual_with_no_check(self):
        for kind, shown in SHOWN.items():
            e = self.entries[self.ids[kind]]
            self.assertEqual(e["status"], "manual", kind)
            self.assertNotIn("file", e, kind)
            self.assertEqual(e["url"], shown, kind)
            self.assertIn(core.credential_note("the URL"), e["notes"], kind)

    def test_body_credential_values_are_manual_with_no_check(self):
        for kind in BODIES:
            e = self.entries[self.ids[kind]]
            self.assertEqual(e["status"], "manual", kind)
            self.assertNotIn("file", e, kind)
            self.assertIn(core.credential_note("the request body"), e["notes"], kind)

    def test_plain_body_and_fragment_are_carried_over(self):
        e = self.entries[self.ids["plain-body"]]
        self.assertEqual(e["url"], PLAIN_URL)
        self.assertNotIn(core.credential_note("the request body"), e["notes"])
        doc = yaml.safe_load(self.files[os.path.join("synthetic-checks", e["file"])])
        request = doc["spec"]["plugin"]["spec"]["request"]
        self.assertEqual(request["body"]["spec"]["content"], PLAIN_BODY)
        self.assertEqual(request["url"], PLAIN_URL)


class DatadogValueTest(Checks, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        bundle = os.path.join(cls.tmp.name, "bundle")
        os.makedirs(os.path.join(bundle, "synthetics"))
        tests = [dd_test("val-h", "Value headers", "https://a.example.com/", dict(VALUE_SECRETS + PLAIN)),
                 dd_test("val-p", "Plain headers", "https://b.example.com/", dict(PLAIN)),
                 dd_test("val-v", "Variable headers", "https://c.example.com/",
                         {"X-Forward": "{{ API_TOKEN }}", "X-Ref": "Bearer {{ API_TOKEN }}"})]
        tests += [dd_test(f"val-{k}", f"URL {k}", url, {}) for k, url in URLS.items()]
        tests += [dd_test(f"val-{k}", f"Body {k}", "https://e.example.com/", {}, b, t) for k, (b, t) in BODIES.items()]
        tests += [dd_test("val-plain-body", "Plain body", PLAIN_URL, {}, PLAIN_BODY, "application/json"),
                  dd_test("val-var-body", "Variable body", "https://e.example.com/", {},
                          json.dumps({"upstream": "Bearer {{ API_TOKEN }}", "assertion": "{{ JWT }}"}),
                          "application/json")]
        for t in tests:
            with open(os.path.join(bundle, "synthetics", f"{t['public_id']}.json"), "w") as f:
                json.dump(t, f)
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "datadog", "--bundle", bundle, "--out", cls.out])
        cls.files = walk(cls.out)
        cls.entries = {e["id"]: e for e in json.loads(cls.files["migration-report.json"])["synthetics"]}
        cls.ids = {"headers": "val-h", "plain": "val-p", "plain-body": "val-plain-body",
                   **{k: f"val-{k}" for k in (*URLS, *BODIES)}}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_template_variables_are_not_credentials(self):
        e = self.entries["val-v"]
        self.assertNotIn("secret_headers", e)
        self.assertEqual(e["status"], "manual")   # Datadog global variables: replace with real values
        doc = yaml.safe_load(self.files[os.path.join("synthetic-checks", e["file"])])
        headers = {h["name"]: h["value"] for h in doc["spec"]["plugin"]["spec"]["request"]["headers"]}
        self.assertEqual(headers, {"X-Forward": "{{ API_TOKEN }}", "X-Ref": "Bearer {{ API_TOKEN }}"})

    def test_template_variables_in_a_fragment_are_not_credentials(self):
        url = "https://h.example.com/callback#access_token={{ API_TOKEN }}&state=1"
        self.assertEqual(dd_synthetics.redact_url(url), (url, False))

    def test_template_variables_in_a_body_are_not_credentials(self):
        e = self.entries["val-var-body"]
        self.assertNotIn(core.credential_note("the request body"), e["notes"])
        doc = yaml.safe_load(self.files[os.path.join("synthetic-checks", e["file"])])
        self.assertEqual(doc["spec"]["plugin"]["spec"]["request"]["body"]["spec"]["content"],
                         json.dumps({"upstream": "Bearer {{ API_TOKEN }}", "assertion": "{{ JWT }}"}))


class SentryValueTest(Checks, unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        bundle = os.path.join(cls.tmp.name, "bundle")
        shutil.copytree(SENTRY_FIXTURE, bundle)
        path = os.path.join(bundle, "detectors.json")
        with open(path) as f:
            dets = json.load(f)
        base = next(d for d in dets if d["id"] == "20")
        cases = [("headers", "https://a.example.com/", VALUE_SECRETS + PLAIN, None),
                 ("plain", "https://b.example.com/", PLAIN, None),
                 *((k, u, [], None) for k, u in URLS.items()),
                 *((k, "https://e.example.com/", [("Content-Type", t)], b) for k, (b, t) in BODIES.items()),
                 ("plain-body", PLAIN_URL, [("Content-Type", "application/json")], PLAIN_BODY)]
        first = max(int(d["id"]) for d in dets) + 1   # new ids: convert refuses a detector id listed twice
        cls.ids = {kind: str(first + i) for i, (kind, *_) in enumerate(cases)}
        for kind, url, headers, body in cases:
            d = copy.deepcopy(base)
            d.update(id=cls.ids[kind], name=f"Value {kind}")
            d["dataSources"][0]["queryObj"].update(url=url, headers=[list(h) for h in headers])
            if body is not None:
                d["dataSources"][0]["queryObj"]["body"] = body
            dets.append(d)
        with open(path, "w") as f:
            json.dump(dets, f)
        cls.out = os.path.join(cls.tmp.name, "out")
        with redirect_stdout(io.StringIO()):
            cli.main(["convert", "sentry", "--bundle", bundle, "--out", cls.out])
        cls.files = walk(cls.out)
        cls.entries = {e["id"]: e for e in json.loads(cls.files["migration-report.json"])["synthetics"]}

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_plain_headers_are_not_credentials(self):
        super().test_plain_headers_are_not_credentials()
        self.assertEqual(self.entries[self.ids["plain"]]["status"], "approximated")   # regions, thresholds


class SecretValueTest(unittest.TestCase):
    """core.synthetics.secret_value: what is and is not a credential by its value alone."""

    def test_credentials(self):
        for v in (f"Bearer {BEARER}", f"BEARER {BEARER}", f"Token {DRF}", f'Token token="{DRF}"',
                  f"Basic {BASIC}", "basic c3ZjOng", f'Digest username="svc", response="{DIGEST}"', JWT, f"id={JWT}"):
            self.assertTrue(core.secret_value(v), v)

    def test_not_credentials(self):
        for v in ("application/json", "Bearer-Monitor/1.0", "Basic tier", "Bearer", "Token Ring Monitor",
                  "{{ API_TOKEN }}", "Bearer {{ API_TOKEN }}", 'Digest username="{{ U }}", response="{{ R }}"',
                  "eyJhbGciOiJIUzI1NiJ9", "550e8400-e29b-41d4-a716-446655440000", "", None):
            self.assertFalse(core.secret_value(v), v)


class SecretInBodyTest(unittest.TestCase):
    """core.synthetics.secret_in_body: credential fields, a JWT anywhere, and whole credential values."""

    def test_credentials(self):
        for b in (*(body for body, _ in BODIES.values()), '{"token": "x"}', f"data={JWT}&x=1",
                  f'{{"a": {{"b": ["Token token=\\"{DRF}\\""]}}}}', f"Basic {BASIC}",
                  '{"upstream": "Bearer abc\\/def+ghi="}'):
            self.assertTrue(core.secret_in_body(b), b)

    def test_not_credentials(self):
        for b in (PLAIN_BODY, '{"upstream": "Bearer {{ TOKEN }}"}', "plan=Basic+tier&note=Bearer+of+good+news",
                  "Bearer of good news, and a Basic tier", '{"q": "query { me { id } }"}', "", None):
            self.assertFalse(core.secret_in_body(b), b)


if __name__ == "__main__":
    unittest.main()
