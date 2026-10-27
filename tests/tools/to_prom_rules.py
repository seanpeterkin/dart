"""Turn convert output into one Prometheus rules file, so `promtool check rules` parses every query.

    python tests/tools/to_prom_rules.py OUT_DIR [OUT_DIR ...] > rules.yaml

Check rules keep their expression, with `$__threshold` replaced by the critical threshold. Dashboard
queries become recording rules. Dash0 template variables (`$__interval`, `$env`) are substituted the
way --validate does it (core.validate._for_validation). Annotations are left out: Dash0 templates such
as `{{ $__threshold }}` are not Prometheus templates.

Every OUT_DIR must be a directory that contributes at least one rule; anything else (a glob that matched
nothing, a golden with no check rules or dashboard queries) is an error, not silently skipped.
"""
import os
import sys

import yaml

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
from dart.core.validate import _for_validation  # noqa: E402


def _queries(node):
    if isinstance(node, dict):
        if node.get("kind") == "PrometheusTimeSeriesQuery":
            yield node["spec"]["query"]
        for v in node.values():
            yield from _queries(v)
    elif isinstance(node, list):
        for v in node:
            yield from _queries(v)


def _yaml_files(path):
    return sorted(os.path.join(path, n) for n in os.listdir(path) if n.endswith(".yaml")) if os.path.isdir(path) else []


def build(out_dirs):
    groups = []
    for n, out in enumerate(out_dirs):
        if not os.path.isdir(out):
            sys.exit(f"{out} is not a directory")
        rules = []
        for path in _yaml_files(os.path.join(out, "check-rules")):
            with open(path) as f:
                doc = yaml.safe_load(f)
            for group in doc["spec"]["groups"]:
                for r in group["rules"]:
                    critical = (r.get("annotations") or {}).get("dash0-threshold-critical", "0")
                    rules.append({"alert": r["alert"], "expr": r["expr"].replace("$__threshold", str(critical)),
                                  "labels": {"file": os.path.basename(path)}})
        for path in _yaml_files(os.path.join(out, "dashboards")):
            with open(path) as f:
                doc = yaml.safe_load(f)
            for i, q in enumerate(_queries(doc)):
                rules.append({"record": f"dart:{os.path.basename(path)[:-5].replace('-', '_')}:{i}",
                              "expr": _for_validation(q)})
        if not rules:
            sys.exit(f"{out} has no check rules or dashboard queries; nothing for promtool to check")
        groups.append({"name": f"dart-{n}-{os.path.basename(os.path.normpath(out))}", "rules": rules})
    return {"groups": groups}


if __name__ == "__main__":
    if len(sys.argv) < 2:
        sys.exit(__doc__)
    yaml.safe_dump(build(sys.argv[1:]), sys.stdout, sort_keys=False, width=1000)
