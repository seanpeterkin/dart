"""Core contracts shared by every source: #16, #17, #18, #19, #33, #38, #39."""
import argparse
import io
import json
import os
import re
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

import requests

from dart import cli, sources
from dart.core import bundle, writer
from dart.core.assets import check_rule, dashboard
from dart.core.model import Asset, ContractError, ConvertResult, SourceError, SourceInfo
from dart.sources.base import Source
from dart.sources.datadog import SOURCE as DATADOG, client as dd_client
from dart.sources.sentry import SOURCE as SENTRY

from test_datadog_export import FakeDatadog, tree
from test_sentry_export import FakeClient as FakeSentry

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def parse(source, *argv):
    p = argparse.ArgumentParser()
    source.add_export_args(p)
    return p.parse_args(list(argv))


def quiet():
    return redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO())


class FakeResponse:
    def __init__(self, status, body=None, headers=None):
        self.status_code, self.headers, self._body = status, headers or {}, body

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise requests.HTTPError(f"HTTP {self.status_code}", response=self)


class FakeSession:
    def __init__(self, *responses):
        self.responses, self.calls = list(responses), 0

    def get(self, url, **kw):
        self.calls += 1
        return self.responses.pop(0)


class DatadogRetryTest(unittest.TestCase):
    """#16: bounded rate-limit backoff and 5xx retries."""

    def client(self, *responses):
        self.slept = []
        self.session = FakeSession(*responses)
        return dd_client.Datadog(site="datadoghq.com", api_key="k", app_key="a", session=self.session,
                                 sleep=self.slept.append)

    def get(self, *responses):
        dd = self.client(*responses)
        with redirect_stderr(io.StringIO()) as err:
            result = dd._get("/x")
        return result, err.getvalue()

    def test_429_waits_for_the_reset_header(self):
        result, err = self.get(FakeResponse(429, headers={"X-RateLimit-Reset": "7"}), FakeResponse(200, {"ok": 1}))
        self.assertEqual(result, {"ok": 1})
        self.assertEqual(self.slept, [8])
        self.assertIn("rate limited, sleeping 8s", err)

    def test_429_without_header_backs_off_exponentially(self):
        self.get(FakeResponse(429), FakeResponse(429), FakeResponse(429), FakeResponse(200, {}))
        self.assertEqual(self.slept, [1, 2, 4])

    def test_huge_reset_is_clamped(self):
        _, err = self.get(FakeResponse(429, headers={"X-RateLimit-Reset": "86400"}), FakeResponse(200, {}))
        self.assertEqual(self.slept, [1])
        self.assertIn("not trusted", err)

    def test_503_then_success(self):
        result, _ = self.get(FakeResponse(503), FakeResponse(200, [1]))
        self.assertEqual(result, [1])
        self.assertEqual(self.slept, [1])

    def test_500_raises_after_the_retries_run_out(self):
        dd = self.client(*[FakeResponse(500) for _ in range(5)])
        with redirect_stderr(io.StringIO()), self.assertRaisesRegex(requests.HTTPError, "after 5 attempts"):
            dd._get("/x")
        self.assertEqual(self.session.calls, 5)
        self.assertEqual(self.slept, list(dd_client.BACKOFF))

    def test_other_client_errors_raise_at_once(self):
        dd = self.client(FakeResponse(403))
        with self.assertRaises(requests.HTTPError):
            dd._get("/x")
        self.assertEqual(self.slept, [])


class VolatileFakeDatadog(FakeDatadog):
    """Run-time state changes between exports; configuration does not."""

    def __init__(self, n, monitor_order=(1, 2)):
        super().__init__()
        self.n, self.order = n, monitor_order

    def dashboard(self, did):
        d = super().dashboard(did)
        d.update(modified_at=f"2026-10-{self.n:02d}", widgets=[{"definition": {"type": "note", "content": "x"}}])
        return d

    def monitors(self, tags=None):
        mons = {1: {"id": 1, "name": "cpu", "query": "avg(last_5m):avg:system.cpu.user{*} > 90",
                    "overall_state": ["OK", "Alert"][self.n % 2], "options": {"b": 1, "a": 2}},
                2: {"id": 2, "name": "mem", "query": "avg(last_5m):avg:system.mem.used{*} > 90",
                    "modified": f"t{self.n}"}}
        return self._call("monitors", [mons[i] for i in self.order])


class DeterministicBundleTest(unittest.TestCase):
    """#17 and #38: byte-identical re-exports, export.json, one writer for both sources."""

    def export(self, fake, out):
        with mock.patch("dart.sources.datadog.client.Datadog", return_value=fake), quiet()[0], quiet()[1]:
            DATADOG.export(parse(DATADOG), out)
        return tree(out)

    def test_unchanged_configuration_exports_byte_identical(self):
        with tempfile.TemporaryDirectory() as tmp:
            a = self.export(VolatileFakeDatadog(1), os.path.join(tmp, "a"))
            b = self.export(VolatileFakeDatadog(2, monitor_order=(2, 1)), os.path.join(tmp, "b"))
        self.assertEqual(a, b)
        mons = json.loads(a["monitors.json"])
        self.assertEqual([m["id"] for m in mons], [1, 2])
        self.assertNotIn("overall_state", mons[0])
        self.assertTrue(a["monitors.json"].endswith(b"\n"))
        self.assertIn(b'"a": 2,\n      "b": 1', a["monitors.json"])   # sorted keys

    def test_export_json_written_last_and_names_the_filters(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "b")
            with mock.patch("dart.sources.datadog.client.Datadog", return_value=FakeDatadog()), \
                    redirect_stdout(io.StringIO()):
                DATADOG.export(parse(DATADOG, "--monitor-tags", "team:x", "--no-synthetics"), out)
            with open(os.path.join(out, "export.json")) as f:
                self.assertEqual(json.load(f), {"version": 1, "source": "datadog",
                                                "filters": {"monitor_tags": "team:x", "no_synthetics": True}})
            self.assertEqual([n for n in os.listdir(out) if n.startswith(".dart-datadog-staging-")], [])
            self.assertFalse(os.path.exists(os.path.join(out, bundle.lock_file("datadog"))))

    def test_interrupted_publish_reads_as_incomplete_and_convert_refuses(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "b")
            self.export(FakeDatadog(), out)
            real = os.replace

            def flaky(src, dst):
                if str(dst).endswith("monitors.json"):
                    raise OSError("disk full")
                return real(src, dst)

            with mock.patch("dart.sources.datadog.client.Datadog", return_value=FakeDatadog()), \
                    mock.patch("dart.sources.datadog.os.replace", side_effect=flaky), \
                    self.assertRaises(OSError), quiet()[0], quiet()[1]:
                DATADOG.export(parse(DATADOG), out)
            self.assertFalse(os.path.exists(os.path.join(out, "export.json")))
            with self.assertRaisesRegex(SystemExit, "incomplete `datadog` bundle"):
                cli.main(["convert", "datadog", "--bundle", out, "--out", os.path.join(tmp, "o")])

    def test_a_running_export_holds_the_lock(self):
        with tempfile.TemporaryDirectory() as out:
            with open(os.path.join(out, bundle.lock_file("datadog")), "w") as f:
                f.write(str(os.getpid()))
            fake = FakeDatadog()
            with mock.patch("dart.sources.datadog.client.Datadog", return_value=fake), \
                    self.assertRaisesRegex(RuntimeError, "another export"):
                DATADOG.export(parse(DATADOG), out)
            self.assertEqual(fake.calls, [])

    def test_both_sources_use_the_core_writer(self):
        from dart.sources import sentry
        self.assertIs(sentry._write_json, bundle.write_json)
        with tempfile.TemporaryDirectory() as tmp, \
                mock.patch("dart.core.bundle.write_json", wraps=bundle.write_json) as w:
            self.export(FakeDatadog(), os.path.join(tmp, "b"))
        self.assertIn("export.json", [os.path.basename(c.args[0]) for c in w.call_args_list])


class OwnerTest(unittest.TestCase):
    """#38: one rule for "whose bundle is this", in core."""

    def make(self, files):
        d = tempfile.mkdtemp()
        self.addCleanup(__import__("shutil").rmtree, d)
        for name, data in files.items():
            path = os.path.join(d, name)
            os.makedirs(os.path.dirname(path), exist_ok=True)
            if data is None:
                os.makedirs(path, exist_ok=True)
            else:
                with open(path, "w") as f:
                    f.write(data)
        return d

    def test_rules(self):
        cases = [
            ({}, "datadog", None),
            ({"export.json": '{"source": "datadog"}'}, "datadog", None),
            ({"export.json": '{"source": "datadog"}'}, "sentry", ("datadog", "export.json")),
            ({"export.json": "{}"}, "datadog", (None, "export.json")),
            ({"monitors.json": "[]"}, "sentry", ("datadog", "monitors.json")),
            ({"monitors.json": "[]"}, "datadog", None),
            ({".dart-sentry-bundle": "sentry"}, "datadog", ("sentry", ".dart-sentry-bundle")),
            ({".dart-sentry-staging-x/a": "{}"}, "datadog", ("sentry", ".dart-sentry-staging-x")),
            ({"export.json": '{"source": "datadog"}', ".dart-sentry-export.lock": "1"}, "datadog",
             ("sentry", ".dart-sentry-export.lock")),
            ({".dart-datadog-export.lock": "1", "monitors.json": "[]"}, "sentry", ("datadog", ".dart-datadog-export.lock")),
        ]
        for files, me, want in cases:
            with self.subTest(files=files, me=me):
                self.assertEqual(bundle.foreign_owner(self.make(files), me), want)


class ConvertChecksBundleSourceTest(unittest.TestCase):
    """#39: convert refuses another source's bundle, in both directions."""

    def test_sentry_bundle_refused_by_datadog_convert(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = os.path.join(tmp, "b")
            with mock.patch("dart.sources.sentry.client.Sentry", return_value=FakeSentry()), quiet()[0], quiet()[1]:
                SENTRY.export(parse(SENTRY), b)
            with self.assertRaisesRegex(SystemExit, "is a `sentry` bundle"):
                cli.main(["convert", "datadog", "--bundle", b, "--out", os.path.join(tmp, "o")])
            self.assertFalse(os.path.exists(os.path.join(tmp, "o")))

    def test_datadog_bundle_refused_by_sentry_convert(self):
        with tempfile.TemporaryDirectory() as tmp:
            b = os.path.join(tmp, "b")
            with mock.patch("dart.sources.datadog.client.Datadog", return_value=FakeDatadog()), quiet()[0], quiet()[1]:
                DATADOG.export(parse(DATADOG), b)
            # Sentry convert is not on the CLI yet; the check it will run is the same function
            with self.assertRaisesRegex(SourceError, "is a `datadog` bundle"):
                cli.check_bundle(b, SENTRY)
            legacy = os.path.join(ROOT, "tests", "fixtures", "datadog")   # no export.json: known by its files
            with self.assertRaisesRegex(SourceError, "is a `datadog` bundle"):
                cli.check_bundle(legacy, SENTRY)

    def test_missing_bundle_refused(self):
        with tempfile.TemporaryDirectory() as tmp, self.assertRaisesRegex(SystemExit, "no bundle at"):
            cli.main(["convert", "datadog", "--bundle", os.path.join(tmp, "nope"), "--out", os.path.join(tmp, "o")])


class NeutralSource(Source):
    info = SourceInfo(key="neutral", display="Neutral", channels_from="alert workflows")

    def __init__(self, result):
        self.result = result

    def convert(self, args, bundle_dir):
        return self.result


def run_neutral(result, out):
    src = NeutralSource(result)
    with mock.patch.dict(sources.SOURCES, {"neutral": src}), redirect_stdout(io.StringIO()):
        writer.write(src.convert(None, None), src.info, out, dataset="d")


def files_under(path):
    return sorted(os.path.relpath(os.path.join(d, n), path) for d, _, ns in os.walk(path) for n in ns)


class WriterContractTest(unittest.TestCase):
    """#33 and #19: the report-entry schema is checked before any file is written; channels are neutral."""

    def rule(self, name="r", channels=()):
        doc, _ = check_rule(NeutralSource.info, name, name, "up > $__threshold", "s", "d", "0", source_id="1")
        return Asset(name=name, source_id="1", doc=doc, channels=list(channels),
                     report={"name": name, "type": "workflow", "query": "q", "status": "translated", "notes": []})

    def test_malformed_entry_fails_before_anything_is_written(self):
        result = ConvertResult(check_rules=[self.rule(), Asset(name="bad", report={"status": "manual"})])
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            with self.assertRaisesRegex(ContractError, r"check_rules\[1\] \('bad'\): `type` must be str"):
                run_neutral(result, out)
            self.assertFalse(os.path.exists(out))
            # and an existing output stays as it was
            run_neutral(ConvertResult(check_rules=[self.rule()]), out)
            before = tree(out)
            with self.assertRaises(ContractError):
                run_neutral(result, out)
            self.assertEqual(tree(out), before)

    def test_each_rule_of_the_schema(self):
        bad = [
            ConvertResult(dashboards=[Asset(name="d", report={"name": "d", "widgets": [{"widget": "w"}]},
                                            doc=dashboard(NeutralSource.info, "d", "1", [], {}))]),
            ConvertResult(dashboards=[Asset(name="d", report={"name": "d", "widgets": []})]),
            ConvertResult(synthetic_checks=[Asset(name="s", report={"status": "nope", "type": "t"})]),
            ConvertResult(check_rules=[self.rule(channels=[{"id": "x", "type": "carrier-pigeon", "target": "t"}])]),
            ConvertResult(check_rules=[self.rule(channels=[{"type": "slack", "target": "t"}])]),
        ]
        for result in bad:
            with self.subTest(result=result), tempfile.TemporaryDirectory() as tmp, self.assertRaises(ContractError):
                run_neutral(result, os.path.join(tmp, "out"))

    def test_channels_by_id_and_display_and_source_wording(self):
        chan = {"id": "workflow-action-17", "display": "Slack #ops (workflow 17)", "type": "slack", "target": "ops"}
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            run_neutral(ConvertResult(check_rules=[self.rule(channels=[chan])]), out)
            with open(os.path.join(out, "terraform", "notification_channels.tf")) as f:
                tf = f.read()
            with open(os.path.join(out, "migration-report.md")) as f:
                md = f.read()
            with open(os.path.join(out, "terraform", "variables.tf")) as f:
                variables = f.read()
            self.assertIn('workflow_action_17 = { type = "slack", name = "Slack #ops (workflow 17)"', tf)
            self.assertIn("# Found in Neutral alert workflows.", tf)
            self.assertIn("found in Neutral alert workflows,", variables)
            self.assertIn("| `Slack #ops (workflow 17)` | slack | `workflow_action_17` |", md)
            out2 = os.path.join(tmp, "out2")
            run_neutral(ConvertResult(check_rules=[self.rule()]), out2)
            with open(os.path.join(out2, "migration-report.md")) as f:
                self.assertIn("None found in alert workflows.", f.read())


class SpanMetricLiteralTest(unittest.TestCase):
    """#18: span metric names live in core.eventquery only."""

    def test_no_span_metric_literal_in_sources(self):
        hits = []
        for d, _, names in os.walk(os.path.join(ROOT, "dart", "sources")):
            for n in names:
                if n.endswith(".py"):
                    with open(os.path.join(d, n)) as f:
                        for i, line in enumerate(f, 1):
                            if re.search(r"""["']dash0\.spans(\.red)?["']""", line):
                                hits.append(f"{n}:{i}")
        self.assertEqual(hits, [])


if __name__ == "__main__":
    unittest.main()
