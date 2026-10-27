"""Convert the same bundle three ways and fail unless the outputs are byte-identical.

    python tests/tools/check_determinism.py [BUNDLE]     (default tests/fixtures/datadog)

1. PYTHONHASHSEED=0   2. PYTHONHASHSEED=1   3. PYTHONHASHSEED=2 on a copy whose monitors.json order
and JSON key order are shuffled and whose files were written in a shuffled order.
"""
import filecmp
import json
import os
import random
import shutil
import subprocess  # nosec B404 - runs this repo's own CLI
import sys
import tempfile

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def shuffled(node, rng):
    if isinstance(node, dict):
        items = list(node.items())
        rng.shuffle(items)
        return {k: shuffled(v, rng) for k, v in items}
    if isinstance(node, list):
        return [shuffled(v, rng) for v in node]
    return node


def shuffled_copy(src, dst, rng):
    files = [os.path.relpath(os.path.join(d, n), src) for d, _, ns in os.walk(src) for n in ns]
    rng.shuffle(files)
    for rel in files:
        target = os.path.join(dst, rel)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        if not rel.endswith(".json"):
            shutil.copy(os.path.join(src, rel), target)
            continue
        with open(os.path.join(src, rel)) as f:
            doc = json.load(f)
        if rel == "monitors.json":
            rng.shuffle(doc)
        with open(target, "w") as f:
            json.dump(shuffled(doc, rng), f, indent=2)


def convert(bundle, out, seed):
    env = dict(os.environ, PYTHONHASHSEED=str(seed), PYTHONPATH=ROOT)
    for k in ("DASH0_DATASET", "DASH0_API_URL", "DASH0_AUTH_TOKEN"):
        env.pop(k, None)
    subprocess.run([sys.executable, "-W", "ignore", "-m", "dart", "convert", "datadog", "--bundle", bundle,  # nosec B603
                    "--out", out, "--dataset", "determinism"], env=env, check=True, stdout=subprocess.DEVNULL)


def differences(a, b, rel=""):
    cmp = filecmp.dircmp(a, b)
    out = [os.path.join(rel, n) for n in cmp.left_only + cmp.right_only + cmp.funny_files]
    out += [os.path.join(rel, n) for n in cmp.common_files
            if not filecmp.cmp(os.path.join(a, n), os.path.join(b, n), shallow=False)]
    for d in cmp.common_dirs:
        out += differences(os.path.join(a, d), os.path.join(b, d), os.path.join(rel, d))
    return out


def main():
    bundle = sys.argv[1] if len(sys.argv) > 1 else os.path.join(ROOT, "tests", "fixtures", "datadog")
    with tempfile.TemporaryDirectory() as tmp:
        copy = os.path.join(tmp, "shuffled")
        shuffled_copy(bundle, copy, random.Random(42))  # nosec B311 - not crypto
        runs = [(bundle, 0), (bundle, 1), (copy, 2)]
        outs = []
        for i, (b, seed) in enumerate(runs):
            out = os.path.join(tmp, f"out{i}")
            convert(b, out, seed)
            outs.append(out)
        bad = {f"run {i}": differences(outs[0], o) for i, o in enumerate(outs[1:], 1)}
        bad = {k: v for k, v in bad.items() if v}
        if bad:
            for k, v in bad.items():
                print(f"{k} differs from run 0: {', '.join(sorted(v))}")
                for rel in sorted(v)[:3]:
                    subprocess.run(["diff", "-u", os.path.join(outs[0], rel), os.path.join(outs[int(k[-1])], rel)])  # nosec
            sys.exit(1)
        print(f"deterministic: {len(runs)} converts of {bundle} are byte-identical")


if __name__ == "__main__":
    main()
