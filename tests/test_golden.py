"""
Golden-file tests over `convert` output.

Runs `dart convert` on the synthetic Datadog and Sentry bundles in tests/fixtures/ and
compares every written file and directory, byte for byte, with tests/golden/.

  python3 -m unittest discover -s tests -v                  # run
  UPDATE_GOLDEN=1 python3 -m unittest discover -s tests     # regenerate golden after an intended change
"""
import contextlib
import difflib
import io
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
import warnings
import zlib
from unittest import mock

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from dart import cli  # noqa: E402
from dart import env as dd_env  # noqa: E402
from dart.core import validate  # noqa: E402

FIXTURES = os.path.join(ROOT, "tests", "fixtures", "datadog")
FIXTURES_MIN = os.path.join(ROOT, "tests", "fixtures", "datadog-minimal")
GOLDEN = os.path.join(ROOT, "tests", "golden", "datadog")
GOLDEN_VALIDATED = os.path.join(ROOT, "tests", "golden", "datadog-validated")
GOLDEN_MIN = os.path.join(ROOT, "tests", "golden", "datadog-minimal")
FIXTURES_SENTRY = os.path.join(ROOT, "tests", "fixtures", "sentry")
GOLDEN_SENTRY = os.path.join(ROOT, "tests", "golden", "sentry")
UPDATE = os.environ.get("UPDATE_GOLDEN") == "1"
KEEP = ".gitkeep"  # git drops empty dirs; golden keeps them with this marker, tree() ignores it


def _credential_key(k):
    return k.startswith(("DD_", "DASH0_", "SENTRY_")) or k == "DART_ENV_FILE"


def clean_env(**extra):
    """os.environ without Datadog/Sentry/Dash0 credentials or settings, plus extra."""
    env = {k: v for k, v in os.environ.items() if not _credential_key(k)}
    env.update(extra)
    return env


def run_convert(bundle, out, *flags, dataset="golden", env=None, dash0=None, source="datadog"):
    """Run convert in-process with no .env loading, a clean environment and stdout swallowed."""
    argv = ["convert", source, "--bundle", bundle, "--out", out] + (["--dataset", dataset] if dataset else []) + list(flags)
    env = clean_env() if env is None else env
    patches = [mock.patch.dict(os.environ, env, clear=True),
               mock.patch.object(cli, "load_env", lambda *a, **k: None),
               mock.patch.object(dd_env, "load_env", lambda *a, **k: None)]
    if dash0 is not None:
        patches.append(mock.patch.object(validate, "Dash0", dash0))
    with contextlib.ExitStack() as stack:
        for p in patches:
            stack.enter_context(p)
        stack.enter_context(contextlib.redirect_stdout(io.StringIO()))
        stack.enter_context(warnings.catch_warnings())
        # cli.cmd_convert reads the bundle with json.load(open(...)); keep that noise out of test output
        warnings.simplefilter("ignore", ResourceWarning)
        cli.main(argv)
        leaked = sorted(k for k in os.environ if _credential_key(k) and k not in env)
        if leaked:
            raise AssertionError(f"environment picked up keys during convert: {leaked}")


def tree(root):
    """-> {relative posix path: bytes} for every file, plus {"dir/": None} for every directory."""
    out = {}
    for d, dirs, names in os.walk(root):
        for n in dirs:
            out[os.path.relpath(os.path.join(d, n), root).replace(os.sep, "/") + "/"] = None
        for n in names:
            if n == KEEP:
                continue
            p = os.path.join(d, n)
            with open(p, "rb") as f:
                out[os.path.relpath(p, root).replace(os.sep, "/")] = f.read()
    return out


def write_tree(root, files):
    shutil.rmtree(root, ignore_errors=True)
    os.makedirs(root)
    for rel, data in sorted(files.items()):
        p = os.path.join(root, *rel.rstrip("/").split("/"))
        if data is None:
            os.makedirs(p, exist_ok=True)
            continue
        os.makedirs(os.path.dirname(p), exist_ok=True)
        with open(p, "wb") as f:
            f.write(data)
    for d, dirs, names in os.walk(root):
        if not dirs and not names:
            open(os.path.join(d, KEEP), "w").close()


def _diff(name, want, got):
    a = want.decode("utf-8", "replace").splitlines(keepends=True)
    b = got.decode("utf-8", "replace").splitlines(keepends=True)
    return "".join(difflib.unified_diff(a, b, f"golden/{name}", f"actual/{name}"))


class FakeDash0:
    """Stands in for core.dash0.Dash0 under --validate: canned, deterministic answers."""
    SYNTHETICS = {
        "inventory-api": ({"location": "de-frankfurt", "statusCode": 200, "duration": 123_600_000,  # rounds to 124 ms, truncates to 123
                                 "passedCriticalAssertions": [{}, {}, {}, {}, {}],
                                 "failedCriticalAssertions": []}, None),
        "status-page": ({"location": "uk-london", "statusCode": 503, "duration": 87_000_000,
                         "passedCriticalAssertions": [],
                         "failedCriticalAssertions": [{"explanation": "status code 503 is not 200"}]}, None),
        "pricing-api": (None, "HTTP 400: invalid synthetic check definition"),
        "search-api": ({"location": "us-oregon", "errorType": "timeout", "errorMessage": "request timed out",
                        "failedCriticalAssertions": []}, None),
    }

    def query(self, promql, window_s=3600):
        # picked by expression (crc32 is stable across processes and hash seeds)
        kind = zlib.crc32(promql.encode()) % 3
        if kind == 0:
            return True, 3, None
        if kind == 1:
            return True, 0, None
        return False, 0, "bad_data: 1:2: parse error: unexpected identifier"

    def test_synthetic_check(self, definition):
        return self.SYNTHETICS[definition["metadata"]["name"]]


class GoldenBase(unittest.TestCase):
    """Convert into a temporary directory and compare with (or, under UPDATE_GOLDEN=1, rewrite) a golden tree."""
    maxDiff = None

    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="dart-golden-")
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def _convert(self, sub, bundle=FIXTURES, *flags, **kw):
        out = os.path.join(self.tmp, sub)
        run_convert(bundle, out, *flags, **kw)
        return tree(out)

    def assertGolden(self, golden_dir, got):
        if UPDATE:
            if os.environ.get("CI") == "true":
                self.fail("UPDATE_GOLDEN=1 rewrites the golden files; never set it in CI")
            write_tree(golden_dir, got)
            self.skipTest(f"golden regenerated in {golden_dir}")
        want = tree(golden_dir)
        self.assertEqual(sorted(want), sorted(got), "set of output files/directories differs from golden")
        diffs = [_diff(n, want[n], got[n]) for n in sorted(want) if want[n] != got[n]]
        if diffs:
            self.fail("convert output differs from golden "
                      "(rerun with UPDATE_GOLDEN=1 if the change is intended):\n" + "\n".join(diffs))


class GoldenConvertTest(GoldenBase):
    def test_convert_matches_golden(self):
        self.assertGolden(GOLDEN, self._convert("out"))

    def test_convert_validated_matches_golden(self):
        got = self._convert("out", FIXTURES, "--validate", dash0=FakeDash0)
        if not UPDATE:
            # the fake must actually drive every rendered branch, or this golden proves less than it claims
            report = got["migration-report.md"].decode()
            for needle in ("· ✔ returns data", "· ∅ no data yet", "· ✖ bad_data", "**Validated against Dash0:**",
                           "✔ passed (de-frankfurt", "✖ status code 503", "✖ HTTP 400", "✖ request timed out",
                           "not run: the basic-auth password", "not run: credential headers"):
                self.assertIn(needle, report)
        self.assertGolden(GOLDEN_VALIDATED, got)

    def test_minimal_bundle_matches_golden(self):
        self.assertGolden(GOLDEN_MIN, self._convert("out", FIXTURES_MIN))

    def test_dataset_falls_back_to_env_then_default(self):
        golden = tree(GOLDEN)["terraform/variables.tf"]
        got = self._convert("env", dataset=None, env=clean_env(DASH0_DATASET="sentinel"))
        self.assertEqual(got["terraform/variables.tf"], golden.replace(b'"golden"', b'"sentinel"'))
        got = self._convert("none", dataset=None, env=clean_env())
        self.assertEqual(got["terraform/variables.tf"], golden.replace(b'"golden"', b'"default"'))

    def test_stale_yaml_removed_other_files_kept(self):
        # a re-run over the same source's output; an unmarked directory is refused (test_per_source_output)
        out = os.path.join(self.tmp, "out")
        run_convert(FIXTURES, out)
        for rel in ("dashboards/stale.yaml", "check-rules/keep.txt"):
            os.makedirs(os.path.join(out, os.path.dirname(rel)), exist_ok=True)
            with open(os.path.join(out, rel), "w") as f:
                f.write("left over from an earlier run\n")
        run_convert(FIXTURES, out)
        self.assertFalse(os.path.exists(os.path.join(out, "dashboards", "stale.yaml")))
        self.assertTrue(os.path.exists(os.path.join(out, "check-rules", "keep.txt")))

    def test_convert_is_deterministic_across_hash_seeds(self):
        # load_env is disabled in the child too: dart/../.env would otherwise be read whatever the cwd
        code = ("import sys, dart.cli as c; c.load_env = lambda *a, **k: None; "
                "c.main(sys.argv[1:])")
        trees = []
        for seed in ("0", "1"):
            out = os.path.join(self.tmp, f"seed{seed}")
            env = clean_env(PYTHONHASHSEED=seed, PYTHONPATH=ROOT)
            subprocess.run([sys.executable, "-W", "ignore", "-c", code, "convert", "datadog", "--bundle", FIXTURES,
                            "--out", out, "--dataset", "golden"],
                           env=env, cwd=self.tmp, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
            trees.append(tree(out))
        a, b = trees
        self.assertEqual(sorted(a), sorted(b))
        diffs = [_diff(n, a[n], b[n]) for n in sorted(a) if a[n] != b[n]]
        self.assertFalse(diffs, "convert output depends on the hash seed:\n" + "\n".join(diffs))

    def test_output_does_not_leak_paths(self):
        outputs = [self._convert("out"), self._convert("val", FIXTURES, "--validate", dash0=FakeDash0)]
        needles = {p.encode() for p in (self.tmp, os.path.realpath(self.tmp), ROOT, os.path.realpath(ROOT))}
        for got in outputs:
            for rel, data in got.items():
                for n in needles:
                    self.assertNotIn(n, data or b"", f"{rel} contains a local path ({n.decode()})")


class SentryGoldenTest(GoldenBase):
    """tests/fixtures/sentry: one detector per conversion path (seanpeterkin/dart#14, phase C1)."""

    def test_convert_matches_golden(self):
        got = self._convert("out", FIXTURES_SENTRY, source="sentry")
        if not UPDATE:
            # the fixture must keep driving every path this golden is meant to pin
            report = got["migration-report.md"].decode()
            for needle in ("metric_issue/static", "metric_issue/dynamic", "metric_issue/percent", "(cron)",
                           "(issue_stream)", "(workflow)", "uptime"):
                self.assertIn(needle, report)
            rules = b"".join(v for k, v in got.items() if k.startswith("check-rules/") and v).decode()
            for needle in ("vector(0)", "5m0s", "dash0-enabled: 'false'", "dash0-threshold-critical: '1.6'"):
                self.assertIn(needle, rules)
            channels = got["terraform/notification_channels.tf"].decode()   # CI validates each type's config
            for kind in ("slack", "pagerduty", "opsgenie", "teams", "email_v2"):
                self.assertIn(f'type = "{kind}"', channels)
        self.assertGolden(GOLDEN_SENTRY, got)


if __name__ == "__main__":
    unittest.main()
