"""
Side-by-side spot check: evaluate each Datadog monitor's query in Datadog and
the translated check rule expression in Dash0, right now, and print both.

This is what convinces people the migration kept the semantics: the same
alert condition yields the same numbers on both platforms, per group.
"""
import json
import os
import re
import time

import requests
import yaml

from ...core.assets import seconds
from ...core.dash0 import Dash0
from ...core.validate import needs_credentials
from .client import Datadog
from .monitors import _LOG_MON, _METRIC_MON, window

ROLLUP = {"avg": "avg", "sum": "sum", "min": "min", "max": "max", "last": "avg", "percentile": "avg"}


def _dd_metric(dd, expr, tagg, win):
    secs = seconds(win)
    method = ROLLUP[tagg]
    # one rollup bucket covering the monitor window
    q = re.sub(r"(\{[^}]*\}(?:\s*by\s*\{[^}]*\})?)((?:\.\w+\([^()]*\))*)",
               lambda m: m.group(1) + re.sub(r"\.rollup\([^)]*\)", "", m.group(2)) + f".rollup({method}, {secs})", expr)
    end = _aligned(secs)
    r = requests.get(dd.base + "/api/v1/query", headers=dd.h, timeout=60,
                     params={"from": end - secs, "to": end, "query": q})
    r.raise_for_status()
    groups = [g.strip() for g in re.findall(r"by\s*\{([^}]*)\}", expr)[0].split(",")] if re.search(r"by\s*\{", expr) else []
    out = {}
    for s in r.json().get("series", []):
        pts = [(p[0], p[1]) for p in s.get("pointlist", []) if p[1] is not None]
        if pts:
            out[_key(s.get("scope", ""), groups)] = pts[-1][1]
    return out, end


def _aligned(secs):
    """End of the last complete rollup bucket, so both platforms see the same window."""
    return (int(time.time()) // secs) * secs


def _dd_logs(dd, q):
    m = _LOG_MON.match(q)
    chain = dict(re.findall(r'\.(\w+)\(([^)]*)\)', m.group("chain")))
    win = chain.get("last", '"5m"').strip('"')
    groups = [g.strip().strip('"') for g in chain.get("by", "").split(",") if g.strip().strip('"')]
    secs = seconds(win)
    end = _aligned(60)
    body = {"compute": [{"aggregation": "count", "type": "total"}],
            "filter": {"from": str((end - secs) * 1000), "to": str(end * 1000), "query": m.group("q").replace('\\"', '"')},
            "group_by": [{"facet": g, "limit": 50} for g in groups]}
    r = requests.post(dd.base + "/api/v2/logs/analytics/aggregate", headers={**dd.h, "Content-Type": "application/json"},
                      data=json.dumps(body), timeout=60)
    r.raise_for_status()
    out = {}
    for b in r.json().get("data", {}).get("buckets", []):
        k = ",".join(str(v).lower() for _, v in sorted(b.get("by", {}).items()))
        out[k or "*"] = b["computes"]["c0"]
    return out, end


def _key(scope, groups):
    tags = dict(p.partition(":")[::2] for p in scope.split(",") if ":" in p)
    return ",".join(sorted(tags.get(g, "").lower() for g in groups)) or "*"


def _d0(d0, expr, at=None):
    e = re.sub(r"\s*(>=|<=|>|<|==|!=)\s*\$__threshold\s*$", "", expr)
    data = {"query": e, "dataset": d0.dataset}
    if at:
        data["time"] = at
    r = requests.post(f"{d0.base}/api/prometheus/api/v1/query", headers=d0.h, timeout=60, data=data)
    try:
        body = r.json()
    except ValueError:
        body = {}
    if body.get("status") != "success":
        raise RuntimeError(f"Dash0 query failed: {body.get('error') or body.get('message') or f'HTTP {r.status_code}'}")
    out = {}
    for s in body.get("data", {}).get("result", []):
        vals = [str(v).lower() for k, v in sorted(s["metric"].items()) if k != "deployment_environment_name"]
        out[",".join(sorted(vals)) or "*"] = float(s["value"][1])
    return out


def compare(report_path):
    with open(report_path) as f:
        rep = json.load(f)
    dd, d0 = Datadog(), Dash0()
    rows = []
    for m in rep["alerts"]:
        if not m.get("promql") or m["status"] == "manual":
            continue
        q = m["query"]
        try:
            if m["type"] == "log alert":
                ddv, at = _dd_logs(dd, q)
            else:
                mm = _METRIC_MON.match(q)
                if not mm:
                    rows.append((m["name"], "(change/anomaly monitor: not spot-checked)", {}, {}))
                    continue
                ddv, at = _dd_metric(dd, mm.group("expr"), mm.group("tagg"), window(mm.group("win")))
            d0v = _d0(d0, m["promql"], at)
        except Exception as e:  # noqa: BLE001
            rows.append((m["name"], f"error: {e}", {}, {}))
            continue
        rows.append((m["name"], "", ddv, d0v))

    for name, note, ddv, d0v in rows:
        print(f"\n{name}")
        if note:
            print(f"  {note}")
            continue
        keys = sorted(set(ddv) | set(d0v))
        if not keys:
            print("  no series on either side")
        for k in keys[:12]:
            a, b = ddv.get(k), d0v.get(k)
            diff = ""
            if a is not None and b is not None:
                base = max(abs(a), abs(b), 1e-9)
                diff = f"  Δ {100 * abs(a - b) / base:.0f}%"
            print(f"  {k[:40]:40s}  datadog={_fmt(a):>12s}  dash0={_fmt(b):>12s}{diff}")


def compare_synthetics(report_path):
    """Datadog's latest result per location vs. a fresh Dash0 test run of the converted check."""
    with open(report_path) as f:
        rep = json.load(f)
    tests = [e for e in rep.get("synthetics", []) if e.get("file")]
    if not tests:
        return
    dd, d0 = Datadog(), Dash0()
    out_dir = os.path.dirname(report_path)
    print("\nSynthetic tests (Datadog latest result vs. Dash0 test run now)")
    for e in tests:
        print(f"\n{e['name']}")
        latest = {}
        for r in dd.synthetic_results(e["id"]):
            loc = r.get("probe_dc", "?")
            if loc not in latest or r.get("check_time", 0) > latest[loc].get("check_time", 0):
                latest[loc] = r
        for loc, r in sorted(latest.items()):
            res = r.get("result") or {}
            ok = res.get("passed", r.get("status") == 0)
            total = (res.get("timings") or {}).get("total")
            print(f"  datadog  {loc:22s} {'passed' if ok else 'FAILED':7s}"
                  + (f" {total:7.0f} ms" if total is not None else ""))
        if not latest:
            print("  datadog  no results yet")
        if needs_credentials(e):
            print(f"  dash0    not test-run: {needs_credentials(e)}")
            continue
        with open(os.path.join(out_dir, "synthetic-checks", e["file"])) as f:
            doc = yaml.safe_load(f)
        att, err = d0.test_synthetic_check(doc)
        if err:
            print(f"  dash0    error: {err}")
            continue
        failed = att.get("failedCriticalAssertions") or []
        ok = not failed and not att.get("errorType")
        print(f"  dash0    {att.get('location', '?'):22s} {'passed' if ok else 'FAILED':7s}"
              f" {(att.get('duration') or 0) / 1e6:7.0f} ms   HTTP {att.get('statusCode')}, "
              f"{len(att.get('passedCriticalAssertions') or [])}/{len(att.get('passedCriticalAssertions') or []) + len(failed)} assertions")
        for f in failed:
            print(f"           ✖ {f.get('explanation')}")


def _fmt(v):
    return "-" if v is None else (f"{v:.4g}")
