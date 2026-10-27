"""Sentry API client: region discovery, auth, Link-header pagination, rate limits, scopes.

seanpeterkin/dart#14, phase A. No network: a scripted FakeSession stands in for requests.
"""
import io
import os
import unittest
from contextlib import redirect_stderr
from unittest import mock

from dart.sources.sentry.client import Sentry, SentryError, SentryHTTPError

ENV = {"SENTRY_AUTH_TOKEN": "tok", "SENTRY_ORG": "acme"}


class FakeResponse:
    def __init__(self, status=200, json=None, headers=None):
        self.status_code = status
        self._json = json
        self.headers = headers or {}

    def json(self):
        return self._json


class FakeSession:
    """Pops scripted responses in order and records every call; an unscripted call fails the test."""

    def __init__(self, *responses):
        self.responses = list(responses)
        self.calls = []

    def get(self, url, headers=None, params=None, timeout=None):
        self.calls.append({"url": url, "headers": dict(headers or {}), "params": dict(params or {})})
        if not self.responses:
            raise AssertionError(f"unscripted request to {url} {params}")
        return self.responses.pop(0)


def org(region_url):
    return FakeResponse(json={"slug": "acme", "links": {"organizationUrl": "https://acme.sentry.io",
                                                        "regionUrl": region_url}})


def client(session, base_url=None, **kw):
    env = dict(ENV, **({"SENTRY_BASE_URL": base_url} if base_url else {}))
    with mock.patch.dict(os.environ, env, clear=True):
        return Sentry(session=session, sleep=kw.get("sleep", lambda s: None), clock=lambda: 1000.0)


class RegionTest(unittest.TestCase):
    def test_discovers_region_and_sends_bearer(self):
        s = FakeSession(org("https://de.sentry.io"), FakeResponse(json=[{"id": "1"}]))
        self.assertEqual(client(s).detectors(), [{"id": "1"}])
        self.assertEqual(len(s.calls), 2)
        self.assertEqual(s.calls[0]["url"], "https://sentry.io/api/0/organizations/acme/")
        self.assertEqual(s.calls[0]["params"], {"detailed": "0"})
        self.assertEqual(s.calls[1]["url"], "https://de.sentry.io/api/0/organizations/acme/detectors/")
        for c in s.calls:
            self.assertEqual(c["headers"]["Authorization"], "Bearer tok")

    def test_offdomain_region_url_refused(self):
        for bad in ("https://evil.example.com", "https://de.sentry.io.evil.com", "https://evilsentry.io",
                    "http://de.sentry.io", "https://sentry.io@evil.com", "https://evil@de.sentry.io"):
            s = FakeSession(org(bad))
            with self.assertRaises(SentryError, msg=bad):
                client(s).detectors()
            self.assertEqual(len(s.calls), 1, bad)   # the token never went to the named host
            self.assertTrue(all("evil" not in c["url"] for c in s.calls))

    def test_sentry_subdomain_region_accepted(self):
        s = FakeSession(org("https://us.sentry.io/"), FakeResponse(json=[]))
        client(s).detectors()
        self.assertEqual(s.calls[1]["url"], "https://us.sentry.io/api/0/organizations/acme/detectors/")

    def test_base_url_override_skips_discovery(self):
        s = FakeSession(FakeResponse(json=[]))
        self.assertEqual(client(s, base_url="https://de.sentry.io").detectors(), [])
        self.assertEqual([c["url"] for c in s.calls], ["https://de.sentry.io/api/0/organizations/acme/detectors/"])

    def test_base_url_override_must_be_https_sentry_io(self):
        for bad in ("http://de.sentry.io", "https://evil@de.sentry.io", "https://sentry.example.com",
                    "https://de.sentry.io.evil.com"):
            s = FakeSession()
            with self.assertRaisesRegex(SentryError, "SENTRY_BASE_URL", msg=bad):
                client(s, base_url=bad)
            self.assertEqual(s.calls, [])

    def test_userinfo_on_sentry_host_refused(self):
        # the only case where the host IS a sentry.io host: just the userinfo clause refuses it
        s = FakeSession(org("https://evil@de.sentry.io"))
        with self.assertRaises(SentryError):
            client(s).detectors()
        self.assertEqual(len(s.calls), 1)

    def test_empty_base_url_from_env_file_still_discovers(self):
        # .env.example ships `SENTRY_BASE_URL=`, which load_env turns into an empty string
        s = FakeSession(org("https://de.sentry.io"), FakeResponse(json=[]))
        with mock.patch.dict(os.environ, dict(ENV, SENTRY_BASE_URL=""), clear=True):
            Sentry(session=s, sleep=lambda x: None).detectors()
        self.assertEqual(s.calls[1]["url"], "https://de.sentry.io/api/0/organizations/acme/detectors/")

    def test_missing_region_url_falls_back_and_warns(self):
        s = FakeSession(FakeResponse(json={"slug": "acme"}), FakeResponse(json=[]))
        err = io.StringIO()
        with redirect_stderr(err):
            client(s).detectors()
        self.assertEqual(s.calls[1]["url"], "https://sentry.io/api/0/organizations/acme/detectors/")
        self.assertIn("regionUrl", err.getvalue())

    def test_region_discovered_once(self):
        s = FakeSession(org("https://de.sentry.io"), FakeResponse(json=[]), FakeResponse(json=[]))
        c = client(s)
        c.detectors()
        c.workflows()
        self.assertEqual(len(s.calls), 3)


def link(prev, nxt, nxt_results):
    return {"Link": f'<https://x/?cursor={prev}>; rel="previous"; results="false"; cursor="{prev}", '
                    f'<https://x/?cursor={nxt}>; rel="next"; results="{nxt_results}"; cursor="{nxt}"'}


class PaginationTest(unittest.TestCase):
    def test_pagination_follows_only_results_true(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}, {"id": "2"}], headers=link("0:0:1", "0:100:0", "true")),
                        FakeResponse(json=[{"id": "3"}], headers=link("0:0:1", "0:200:0", "false")))
        out = client(s, base_url="https://de.sentry.io").detectors()
        self.assertEqual(out, [{"id": "1"}, {"id": "2"}, {"id": "3"}])
        self.assertEqual(len(s.calls), 2)
        self.assertNotIn("cursor", s.calls[0]["params"])
        self.assertEqual(s.calls[1]["params"]["cursor"], "0:100:0")
        self.assertEqual(s.calls[1]["params"]["per_page"], 100)
        self.assertEqual(s.calls[1]["url"], s.calls[0]["url"])   # same path, not the header URL

    def test_pagination_cursor_loop_raises(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}], headers=link("0:0:1", "0:100:0", "true")),
                        FakeResponse(json=[{"id": "2"}], headers=link("0:0:1", "0:100:0", "true")))
        with self.assertRaisesRegex(SentryError, "pagination loop"):
            client(s, base_url="https://de.sentry.io").detectors()

    def test_next_without_cursor_raises_not_truncates(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}],
                                     headers={"Link": '<https://x/>; rel="next"; results="true"'}))
        with self.assertRaises(SentryError):
            client(s, base_url="https://de.sentry.io").detectors()

    def test_project_ids_passed_to_lists(self):
        # Sentry's `project` parameter takes numeric ids; export resolves --project slugs before calling
        s = FakeSession(FakeResponse(json=[]), FakeResponse(json=[]), FakeResponse(json=[]))
        c = client(s, base_url="https://de.sentry.io")
        c.detectors(project_ids=["2", "11"])
        c.workflows(project_ids=["2"])
        c.detectors()
        self.assertEqual(s.calls[0]["params"]["project"], ["2", "11"])
        self.assertEqual(s.calls[1]["params"]["project"], ["2"])
        self.assertNotIn("project", s.calls[2]["params"])

    def test_next_without_results_attribute_raises_not_truncates(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}],
                                     headers={"Link": '<https://x/>; rel="next"; cursor="0:100:0"'}))
        with self.assertRaisesRegex(SentryError, "results"):
            client(s, base_url="https://de.sentry.io").detectors()
        self.assertEqual(len(s.calls), 1)

    def test_results_false_stops(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}], headers=link("0:0:1", "0:100:0", "false")))
        self.assertEqual(client(s, base_url="https://de.sentry.io").detectors(), [{"id": "1"}])

    def test_empty_page_announcing_next_raises(self):
        s = FakeSession(FakeResponse(json=[{"id": "1"}], headers=link("0:0:1", "0:100:0", "true")),
                        FakeResponse(json=[], headers=link("0:0:1", "0:200:0", "true")))
        with self.assertRaisesRegex(SentryError, "empty page"):
            client(s, base_url="https://de.sentry.io").detectors()
        self.assertEqual(len(s.calls), 2)

    def test_page_cap(self):
        s = FakeSession(*[FakeResponse(json=[{"id": str(i)}], headers=link("0:0:1", f"0:{i}:0", "true"))
                          for i in range(1, 4)])
        with mock.patch("dart.sources.sentry.client.MAX_PAGES", 3):
            with self.assertRaisesRegex(SentryError, "more than 3 pages"):
                client(s, base_url="https://de.sentry.io").detectors()
        self.assertEqual(len(s.calls), 3)


class RetryTest(unittest.TestCase):
    def setUp(self):
        quiet = mock.patch("sys.stderr", new_callable=io.StringIO)   # retry messages; asserted where it matters
        quiet.start()
        self.addCleanup(quiet.stop)
    def test_429_sleeps_until_sentry_reset(self):
        slept = []
        s = FakeSession(FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "1005", "X-RateLimit-Reset": "50"}),
                        FakeResponse(json=[{"id": "1"}]))
        out = client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual(slept, [6])
        self.assertEqual(out, [{"id": "1"}])

    def test_429_announces_sleep_on_stderr(self):
        err = io.StringIO()
        s = FakeSession(FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "1005"}), FakeResponse(json=[]))
        with redirect_stderr(err):
            client(s, base_url="https://de.sentry.io").detectors()
        self.assertIn("rate limited, sleeping 6s", err.getvalue())

    def test_429_reset_beyond_cap_backs_off_with_warning(self):
        slept, err = [], io.StringIO()
        s = FakeSession(FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "1300"}),   # 301 s away
                        FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "99999"}),
                        FakeResponse(json=[{"id": "1"}]))
        with redirect_stderr(err):
            out = client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual((slept, out), ([1, 2], [{"id": "1"}]))
        self.assertIn("not trusted", err.getvalue())

    def test_429_reset_beyond_cap_raises_only_when_attempts_run_out(self):
        slept = []
        s = FakeSession(*[FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "5000"}) for _ in range(5)])
        with self.assertRaises(SentryHTTPError):
            client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual((slept, len(s.calls)), ([1, 2, 4, 8], 5))

    def test_429_reset_at_cap_sleeps(self):
        slept = []
        s = FakeSession(FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "1299"}), FakeResponse(json=[]))
        client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual(slept, [300])

    def test_503_with_reset_header_uses_backoff(self):
        slept = []
        s = FakeSession(FakeResponse(503, headers={"X-Sentry-Rate-Limit-Reset": "1100"}), FakeResponse(json=[]))
        client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual(slept, [1])

    def test_429_reset_in_the_past_sleeps_at_least_one_second(self):
        slept = []
        s = FakeSession(FakeResponse(429, headers={"X-Sentry-Rate-Limit-Reset": "900"}), FakeResponse(json=[]))
        client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual(slept, [1])

    def test_429_without_header_backs_off_then_raises(self):
        slept = []
        s = FakeSession(*[FakeResponse(429) for _ in range(5)])
        with self.assertRaises(SentryHTTPError):
            client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual(slept, [1, 2, 4, 8])
        self.assertEqual(len(s.calls), 5)

    def test_503_backs_off_then_succeeds(self):
        slept = []
        s = FakeSession(FakeResponse(503), FakeResponse(502), FakeResponse(json=[{"id": "1"}]))
        out = client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual((slept, out), ([1, 2], [{"id": "1"}]))

    def test_404_not_retried(self):
        slept = []
        s = FakeSession(FakeResponse(404))
        with self.assertRaises(SentryHTTPError):
            client(s, base_url="https://de.sentry.io", sleep=slept.append).detectors()
        self.assertEqual((len(s.calls), slept), (1, []))

    def test_403_names_scope(self):
        s = FakeSession(FakeResponse(403))
        with self.assertRaisesRegex(SentryHTTPError, "alerts:read"):
            client(s, base_url="https://de.sentry.io").detectors()
        self.assertEqual(len(s.calls), 1)


class ScopeAndCredentialTest(unittest.TestCase):
    def test_members_403_returns_none_empty_returns_list(self):
        c = client(FakeSession(FakeResponse(403)), base_url="https://de.sentry.io")
        self.assertIsNone(c.members())
        c = client(FakeSession(FakeResponse(200, json=[])), base_url="https://de.sentry.io")
        self.assertEqual(c.members(), [])

    def test_teams_401_returns_none(self):
        c = client(FakeSession(FakeResponse(401)), base_url="https://de.sentry.io")
        self.assertIsNone(c.teams())

    def test_non_json_answer_is_a_sentry_error(self):
        class Html(FakeResponse):
            def json(self):
                raise ValueError("Expecting value: line 1 column 1 (char 0)")
        c = client(FakeSession(Html(200)), base_url="https://de.sentry.io")
        with self.assertRaisesRegex(SentryError, "HTTP 200 but no JSON"):
            c.detectors()

    def test_members_500_is_not_swallowed(self):
        c = client(FakeSession(FakeResponse(500)), base_url="https://de.sentry.io")
        with self.assertRaises(SentryHTTPError):
            c.members()

    def test_missing_token_names_env_var(self):
        with mock.patch.dict(os.environ, {"SENTRY_ORG": "acme"}, clear=True):
            with self.assertRaisesRegex(SentryError, "SENTRY_AUTH_TOKEN"):
                Sentry(session=FakeSession())

    def test_missing_org_names_env_var(self):
        with mock.patch.dict(os.environ, {"SENTRY_AUTH_TOKEN": "tok"}, clear=True):
            with self.assertRaisesRegex(SentryError, "SENTRY_ORG"):
                Sentry(session=FakeSession())

    def test_endpoints(self):
        s = FakeSession(*[FakeResponse(json=[]) for _ in range(5)], FakeResponse(json={"id": "7"}))
        c = client(s, base_url="https://de.sentry.io")
        c.dashboards(), c.workflows(), c.projects(), c.members(), c.teams(), c.dashboard("7")
        base = "https://de.sentry.io/api/0/organizations/acme/"
        self.assertEqual([x["url"] for x in s.calls],
                         [base + p for p in ("dashboards/", "workflows/", "projects/", "members/", "teams/",
                                             "dashboards/7/")])


if __name__ == "__main__":
    unittest.main()
