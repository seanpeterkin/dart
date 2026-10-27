"""Shared formatting helpers, and the CI tools that must cover every source's fixtures and goldens."""
import importlib.util
import json
import os
import random
import re
import tempfile
import unittest
from decimal import Decimal

import yaml

from dart.core.assets import duration, number, seconds

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURES = os.path.join(ROOT, "tests", "fixtures")


def _load_tool(name):
    spec = importlib.util.spec_from_file_location(name, os.path.join(ROOT, "tests", "tools", f"{name}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


determinism = _load_tool("check_determinism")
prom_rules = _load_tool("to_prom_rules")


class SharedFormattingTest(unittest.TestCase):
    def test_number_format(self):
        for value, text in ((5.0, "5"), (0.25, "0.25"), ("5", "5"), (Decimal("1.6"), "1.6"), (None, None)):
            self.assertEqual(number(value), text, value)

    def test_no_private_number_formatter_in_sources(self):
        found = []
        for d, _, names in os.walk(os.path.join(ROOT, "dart", "sources")):
            for n in names:
                if n.endswith(".py"):
                    with open(os.path.join(d, n)) as f:
                        if re.search(r"^\s*def (_num|_secs|duration|number|seconds)\(", f.read(), re.M):
                            found.append(os.path.relpath(os.path.join(d, n), ROOT))
        self.assertEqual(found, [], "use dart.core.assets.number / duration / seconds")

    def test_seconds(self):
        for text, secs in (("30s", 30), ("5m", 300), ("1h", 3600), ("2d", 172800), ("1w", 604800)):
            self.assertEqual(seconds(text), secs, text)

    def test_duration(self):
        for secs, text in ((60, "1m"), (3600, "1h"), (90, "90s"), (86400, "24h")):
            self.assertEqual(duration(secs), text, secs)


class DeterminismToolTest(unittest.TestCase):
    def test_source_of(self):
        self.assertEqual(determinism.source_of(os.path.join(FIXTURES, "datadog")), "datadog")   # legacy files
        self.assertEqual(determinism.source_of(os.path.join(FIXTURES, "datadog-minimal")), "datadog")   # export.json
        with tempfile.TemporaryDirectory() as tmp, self.assertRaises(SystemExit):
            determinism.source_of(tmp)

    def test_shuffle_every_root_array(self):
        with tempfile.TemporaryDirectory() as tmp:
            src, dst = os.path.join(tmp, "src"), os.path.join(tmp, "dst")
            os.makedirs(os.path.join(src, "sub"))
            items = list(range(20))
            for name, doc in (("a.json", items), ("b.json", items), ("c.json", {"k": [1, 2, 3]}),
                              (os.path.join("sub", "d.json"), items)):   # not at the bundle root: order kept
                with open(os.path.join(src, name), "w") as f:
                    json.dump(doc, f)
            determinism.shuffled_copy(src, dst, random.Random(42))  # nosec B311 - not crypto

            def load(name):
                with open(os.path.join(dst, name)) as f:
                    return json.load(f)
            for name in ("a.json", "b.json"):
                got = load(name)
                self.assertNotEqual(got, items, name)
                self.assertEqual(sorted(got), items, name)
            self.assertEqual(load("c.json"), {"k": [1, 2, 3]})
            self.assertEqual(load(os.path.join("sub", "d.json")), items)


class PromRulesToolTest(unittest.TestCase):
    def test_every_golden_contributes_rules(self):
        groups = prom_rules.build([os.path.join(ROOT, "tests", "golden", "datadog-minimal")])["groups"]
        self.assertTrue(groups[0]["rules"])

    def test_dir_without_rules_is_refused(self):
        with tempfile.TemporaryDirectory() as tmp:
            os.makedirs(os.path.join(tmp, "check-rules"))
            with self.assertRaises(SystemExit) as cm:
                prom_rules.build([tmp])
            self.assertIn("no check rules or dashboard queries", str(cm.exception.code))

    def test_missing_dir_is_refused(self):   # e.g. a glob that matched nothing and stayed literal
        with self.assertRaises(SystemExit) as cm:
            prom_rules.build([os.path.join(ROOT, "tests", "golden", "*")])
        self.assertIn("not a directory", str(cm.exception.code))


class CiWorkflowTest(unittest.TestCase):
    def test_ci_globs_fixtures_and_goldens(self):
        path = os.path.join(ROOT, ".github", "workflows", "ci.yml")
        with open(path) as f:
            text = f.read()
        jobs = yaml.safe_load(text)["jobs"]

        def runs(job):
            return "\n".join(s.get("run", "") for s in jobs[job]["steps"])
        self.assertIn("tests/fixtures/*/", runs("determinism"))
        self.assertIn("tests/golden/*/", runs("promql"))
        self.assertNotIn("tests/golden/datadog ", text)


if __name__ == "__main__":
    unittest.main()
