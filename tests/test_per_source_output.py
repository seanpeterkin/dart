"""Each source's converted output stays separate. seanpeterkin/dart#23.

Converting a second source into the same directory used to delete the first source's YAML and
rewrite its Terraform module, so the next `terraform apply` destroyed the first source's assets.
"""
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stdout
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from dart import cli, sources  # noqa: E402
from dart.core import writer  # noqa: E402
from dart.core.assets import dashboard  # noqa: E402
from dart.core.model import Asset, ConvertResult, SourceInfo  # noqa: E402
from dart.sources.base import Source  # noqa: E402
from test_golden import FIXTURES, GOLDEN, clean_env, tree  # noqa: E402


class FakeSource(Source):
    """A second source: one dashboard, no network."""
    info = SourceInfo(key="fake", display="Fake")

    def __init__(self):
        self.exported = []

    def export(self, args, out_dir):
        self.exported.append(out_dir)
        os.makedirs(out_dir, exist_ok=True)

    def convert(self, args, bundle_dir):
        doc = dashboard(self.info, "Fake overview", "f1", [], {})
        return ConvertResult(dashboards=[Asset(name="Fake overview", source_id="f1", doc=doc,
                                               report={"widgets": []})])


class PerSourceOutputTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dart-per-source-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.fake = FakeSource()
        for p in (mock.patch.dict(sources.SOURCES, {"fake": self.fake}),
                  mock.patch.dict(os.environ, clean_env(), clear=True),
                  mock.patch.object(cli, "load_env", lambda *a, **k: None)):
            p.start()
            self.addCleanup(p.stop)

    def run_cli(self, *argv):
        with redirect_stdout(io.StringIO()):
            cli.main(list(argv))

    def datadog(self, out, *extra):
        self.run_cli("convert", "datadog", "--bundle", FIXTURES, "--out", out, "--dataset", "golden", *extra)

    def fake_convert(self, out):
        self.run_cli("convert", "fake", "--bundle", self.tmp, "--out", out)

    def assertRefused(self, fn, *needles):
        with self.assertRaises(SystemExit) as cm:
            fn()
        msg = str(cm.exception.code)
        for n in needles:
            self.assertIn(n, msg)
        return msg

    def _write(self, out, rel, text="x\n"):
        p = os.path.join(out, *rel.split("/"))
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "w") as f:
            f.write(text)

    # ---- cross-source

    def test_second_source_refused_and_first_source_untouched(self):
        out = os.path.join(self.tmp, "out")
        self.datadog(out)
        before = tree(out)
        msg = self.assertRefused(lambda: self.fake_convert(out), "`datadog`", "`fake`", "--out")
        self.assertIn(out, msg)
        self.assertEqual(tree(out), before)

    def test_refusal_is_not_datadog_specific(self):
        out = os.path.join(self.tmp, "out")
        self.fake_convert(out)
        before = tree(out)
        self.assertRefused(lambda: self.datadog(out), "`datadog`", "`fake`")
        self.assertEqual(tree(out), before)

    def test_migrate_refuses_before_exporting(self):
        out = os.path.join(self.tmp, "out")
        self.datadog(out)
        before = tree(out)
        self.assertRefused(lambda: self.run_cli("migrate", "fake", "--out", out), "`datadog`", "`fake`")
        self.assertEqual(self.fake.exported, [])
        self.assertEqual(tree(out), before)

    # ---- same source

    def test_same_source_reconvert_matches_golden(self):
        out = os.path.join(self.tmp, "out")
        self.datadog(out)
        self.datadog(out)
        self.assertEqual(tree(out), tree(GOLDEN))

    def test_same_source_reconvert_fake(self):
        out = os.path.join(self.tmp, "out")
        self.fake_convert(out)
        self.fake_convert(out)
        self.assertEqual(os.listdir(os.path.join(out, "dashboards")), ["fake-overview.yaml"])

    # ---- default paths

    def _parsed_out(self, *argv):
        return cli.build_parser().parse_args(list(argv)).out

    def test_default_output_is_per_source(self):
        for cmd in ("convert", "migrate", "compare"):
            dd, fk = self._parsed_out(cmd, "datadog"), self._parsed_out(cmd, "fake")
            self.assertEqual(dd, os.path.join("dash0", "datadog"), cmd)
            self.assertEqual(fk, os.path.join("dash0", "fake"), cmd)

    def test_explicit_out_respected_exactly(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.run_cli("convert", "fake", "--bundle", self.tmp, "--out", "dash0")
        self.assertEqual(os.listdir(os.path.join("dash0", "dashboards")), ["fake-overview.yaml"])
        self.assertFalse(os.path.exists(os.path.join("dash0", "fake")))
        self.run_cli("migrate", "fake", "--out", "elsewhere")
        self.assertEqual(self.fake.exported, ["fake-export"])
        self.assertEqual(os.listdir(os.path.join("elsewhere", "dashboards")), ["fake-overview.yaml"])
        with open(os.path.join("elsewhere", "migration-report.json")) as f:
            self.assertEqual(json.load(f)["source"], "fake")

    def test_defaults_let_two_sources_coexist(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.run_cli("convert", "datadog", "--bundle", FIXTURES, "--dataset", "golden")
        self.run_cli("convert", "fake", "--bundle", self.tmp)
        self.assertEqual(tree(os.path.join("dash0", "datadog")), tree(GOLDEN))
        self.assertEqual(os.listdir(os.path.join("dash0", "fake", "dashboards")), ["fake-overview.yaml"])

    def test_migrate_bundle_lands_beside_output(self):
        # the bundle holds raw definitions (secrets included), so it stays out of the committed output (#27)
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        self.run_cli("migrate", "fake")
        self.assertEqual(self.fake.exported, ["fake-export"])
        self.assertTrue(os.path.isfile(os.path.join("dash0", "fake", "migration-report.json")))
        self.run_cli("migrate", "fake", "--bundle", "b")
        self.assertEqual(self.fake.exported[-1], "b")

    def test_migrate_refuses_a_bundle_inside_the_output(self):
        cwd = os.getcwd()
        os.chdir(self.tmp)
        self.addCleanup(os.chdir, cwd)
        with self.assertRaises(SystemExit) as cm:
            self.run_cli("migrate", "fake", "--out", "o", "--bundle", os.path.join("o", "fake-export"))
        self.assertIn("inside --out", str(cm.exception))
        self.assertEqual(self.fake.exported, [])

    # ---- no or unreadable marker

    def test_unmarked_converted_yaml_refused(self):
        for sub in ("dashboards", "check-rules", "synthetic-checks"):
            out = os.path.join(self.tmp, sub)
            self._write(out, f"{sub}/old.yaml")
            before = tree(out)
            self.assertRefused(lambda out=out: self.datadog(out), "migration-report.json", "`datadog`")
            self.assertEqual(tree(out), before, sub)

    def test_unmarked_terraform_refused(self):
        out = os.path.join(self.tmp, "out")
        self._write(out, "terraform/dashboards.tf")
        before = tree(out)
        self.assertRefused(lambda: self.datadog(out), "migration-report.json")
        self.assertEqual(tree(out), before)

    def test_marker_without_source_refused(self):
        out = os.path.join(self.tmp, "out")
        self._write(out, "migration-report.json", json.dumps({"dashboards": []}))
        before = tree(out)
        self.assertRefused(lambda: self.datadog(out), "migration-report.json")
        self.assertEqual(tree(out), before)

    def test_unreadable_marker_refused(self):
        out = os.path.join(self.tmp, "out")
        self._write(out, "migration-report.json", "{not json")
        before = tree(out)
        self.assertRefused(lambda: self.datadog(out), "migration-report.json")
        self.assertEqual(tree(out), before)

    def test_non_object_marker_refused(self):
        for i, text in enumerate(("[]", "null", '"datadog"')):
            out = os.path.join(self.tmp, f"out{i}")
            self._write(out, "migration-report.json", text)
            before = tree(out)
            self.assertRefused(lambda out=out: self.datadog(out), "migration-report.json")
            self.assertEqual(tree(out), before, text)

    def test_marker_that_is_a_directory_refused(self):
        out = os.path.join(self.tmp, "out")
        self._write(out, "migration-report.json/inside.txt")
        before = tree(out)
        self.assertRefused(lambda: self.datadog(out), "migration-report.json")
        self.assertEqual(tree(out), before)
        self.assertFalse(os.path.exists(os.path.join(out, "dashboards")))

    # ---- a run that dies partway

    def crash_while_publishing(self, out):
        """Convert into `out`, dying as the finished report is moved into place (after the YAML)."""
        real_replace = os.replace

        def replace(src, dst):
            if writer.STAGING_PREFIX in str(src) and str(dst) == os.path.join(out, "migration-report.json"):
                raise KeyboardInterrupt
            return real_replace(src, dst)

        with mock.patch("dart.core.writer.os.replace", side_effect=replace):
            with self.assertRaises(KeyboardInterrupt):
                self.datadog(out)

    def test_failed_first_run_leaves_nothing_and_can_be_rerun(self):
        out = os.path.join(self.tmp, "out")
        with mock.patch("dart.core.terraform.write", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.datadog(out)
        self.assertFalse(os.path.exists(out))   # built in staging; nothing was published (#41)
        self.datadog(out)
        self.assertEqual(tree(out), tree(GOLDEN))

    def test_failed_reconvert_leaves_previous_output_untouched(self):
        out = os.path.join(self.tmp, "out")
        self.datadog(out)
        before = tree(out)
        with mock.patch("dart.core.report.write", side_effect=KeyboardInterrupt):
            with self.assertRaises(KeyboardInterrupt):
                self.datadog(out)
        self.assertEqual(tree(out), before)

    def test_crash_while_publishing_is_flagged_and_can_be_rerun(self):
        out = os.path.join(self.tmp, "out")
        self.crash_while_publishing(out)
        with open(os.path.join(out, "migration-report.json")) as f:
            self.assertEqual(json.load(f), {"source": "datadog", "pending": True})
        self.datadog(out)
        self.assertEqual(tree(out), tree(GOLDEN))

    def test_failed_validation_can_be_rerun(self):
        out = os.path.join(self.tmp, "out")
        with self.assertRaises(KeyError):   # --validate without DASH0_API_URL
            self.datadog(out, "--validate")
        self.assertFalse(os.path.exists(out))
        self.datadog(out)
        self.assertEqual(tree(out), tree(GOLDEN))

    def test_unfinished_output_still_refuses_another_source(self):
        out = os.path.join(self.tmp, "out")
        self.crash_while_publishing(out)
        before = tree(out)
        self.assertRefused(lambda: self.fake_convert(out), "`datadog`", "`fake`")
        self.assertEqual(tree(out), before)

    # ---- compare reads only its own source's finished report

    def compare(self, out):
        with mock.patch.object(sources.SOURCES["datadog"], "compare") as cmp:
            self.run_cli("compare", "datadog", "--out", out)
        return cmp

    def test_compare_refuses_another_sources_output(self):
        out = os.path.join(self.tmp, "out")
        self.fake_convert(out)
        with mock.patch.object(sources.SOURCES["datadog"], "compare") as cmp:
            self.assertRefused(lambda: self.run_cli("compare", "datadog", "--out", out), "`fake`", "`datadog`")
        cmp.assert_not_called()

    def test_compare_refuses_unfinished_or_missing_report(self):
        out = os.path.join(self.tmp, "out")
        with mock.patch.object(sources.SOURCES["datadog"], "compare") as cmp:
            self.assertRefused(lambda: self.run_cli("compare", "datadog", "--out", out), "migration-report.json")
            self.crash_while_publishing(out)
            self.assertRefused(lambda: self.run_cli("compare", "datadog", "--out", out), "did not finish")
        cmp.assert_not_called()

    def test_compare_reads_own_finished_report(self):
        out = os.path.join(self.tmp, "out")
        self.datadog(out)
        self.compare(out).assert_called_once_with(mock.ANY, out)

    def test_unrelated_files_are_not_converted_output(self):
        out = os.path.join(self.tmp, "out")
        self._write(out, "README.md")
        self._write(out, "check-rules/keep.txt")
        self.datadog(out)
        self.assertTrue(os.path.exists(os.path.join(out, "README.md")))
        self.assertTrue(os.path.exists(os.path.join(out, "check-rules", "keep.txt")))


if __name__ == "__main__":
    unittest.main()
