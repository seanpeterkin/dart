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
from .monitors import _LOG_MON, _METRIC_MON, _SPAN_MON, _chain, window

ROLLUP = {"avg": "avg", "sum": "sum", "min": "min", "max": "max", "last": "avg", "percentile": "avg"}


def _dd_metric(dd, expr, tagg, win, mapping=None):
    """The monitor's value per group over the window ending at the last ingested minute: Datadog's
    per-minute rollup (per 5 minutes beyond a day), aggregated here the way the monitor aggregates time."""
    secs = seconds(win)
    step = 60 if secs <= 86400 else 300
    method = ROLLUP[tagg]
    if re.search(r"\.rollup\(", expr):
        q = expr   # the monitor's own rollup defines the buckets its time aggregation runs over
    else:
        q = re.sub(r"(\{[^}]*\}(?:\s*by\s*\{[^}]*\})?)((?:\.\w+\([^()]*\))*)",
                   lambda m: m.group(1) + m.group(2) + f".rollup({method}, {step})", expr)
    end = _aligned(60)   # the same moment the Dash0 rule is evaluated at, not a multiple of the window
    if tagg == "percentile":
        # one percentile over the whole window, as the Dash0 rule computes it: a single bucket
        end, step = _aligned(secs), secs
        q = re.sub(r"\.rollup\([^)]*\)", "", q)
        q = re.sub(r"(\{[^}]*\}(?:\s*by\s*\{[^}]*\})?)((?:\.\w+\([^()]*\))*)",
                   lambda m: m.group(1) + m.group(2) + f".rollup(avg, {secs})", q)
    r = requests.get(dd.base + "/api/v1/query", headers=dd.h, timeout=60,
                     params={"from": end - secs, "to": end, "query": q})
    r.raise_for_status()
    groups = [g.strip() for g in re.findall(r"by\s*\{([^}]*)\}", expr)[0].split(",")] if re.search(r"by\s*\{", expr) else []
    out = {}
    for s in r.json().get("series", []):
        vals = [p[1] for p in s.get("pointlist", []) if p[1] is not None]
        if vals:
            metric = re.search(r"([A-Za-z_][\w.]*)\{", expr)
            maps = {g: (mapping.tag(g, "apm" if "trace." in expr else "otel", metric and metric.group(1))[1]
                        if mapping else (lambda v: v)) for g in groups}
            out[_key(s.get("scope", ""), groups, s.get("tag_set"), maps)] = _over_time(tagg, vals)
    return out, end


def _over_time(tagg, vals):
    if tagg == "sum":
        return sum(vals)
    if tagg in ("min", "max"):
        return min(vals) if tagg == "min" else max(vals)
    if tagg == "last":
        return vals[-1]
    return sum(vals) / len(vals)   # avg (and percentile, approximately)


# Datadog is still ingesting its newest minute: live, a 15-minute window ending at the last complete minute
# read 2% low in Datadog, and every window ending a minute earlier matched Dash0 exactly. Both sides end
# this much earlier.
INGEST_LAG = 60


def _aligned(secs):
    """End of the last `secs` bucket Datadog has finished ingesting."""
    return ((int(time.time()) - INGEST_LAG) // secs) * secs


def _dd_logs(dd, q, mapping=None):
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
        vals = [mapping.log_value(f, str(v)) if mapping else str(v) for f, v in (b.get("by") or {}).items()]
        out[",".join(sorted(v.lower() for v in vals)) or "*"] = b["computes"]["c0"]
    return out, end


def _dd_spans(dd, q, mapping=None):
    """A trace-analytics monitor's value per group, from Datadog's span analytics API, over the window
    ending at the last ingested minute (Datadog's @duration is in nanoseconds, as the Dash0 rule is)."""
    m = _SPAN_MON.match(q)
    rollup, by, win = _chain(m)
    secs = seconds(win)
    end = _aligned(60)
    compute = {"aggregation": rollup[0], "type": "total", **({"metric": rollup[1]} if len(rollup) > 1 else {})}
    body = {"data": {"type": "aggregate_request", "attributes": {
        "compute": [compute], "group_by": [{"facet": g, "limit": 50} for g in by],
        "filter": {"from": str((end - secs) * 1000), "to": str(end * 1000), "query": m.group("q").replace('\\"', '"')}}}}
    r = requests.post(dd.base + "/api/v2/spans/analytics/aggregate", headers={**dd.h, "Content-Type": "application/json"},
                      data=json.dumps(body), timeout=60)
    r.raise_for_status()
    out = {}
    for bucket in r.json().get("data", []):
        attrs = bucket.get("attributes") or {}
        vals = [mapping.tag(f.lstrip("@"), "apm")[1](str(v)) if mapping else str(v)
                for f, v in (attrs.get("by") or {}).items()]
        k = ",".join(sorted(v.lower() for v in vals))
        value = (attrs.get("compute") or {}).get("c0")
        if value is not None:
            out[k or "*"] = float(value)
    return out, end


def _key(scope, groups, tag_set=None, maps=None):
    """Group values of a Datadog series, as Dash0 label values (value mappings applied), sorted like
    `_d0` sorts them. `tag_set` holds only the group tags; `scope` also repeats the query's filters, so a
    filter like `groupid:housekeeping--*` must not stand in for a group value."""
    tags = {}
    for part in (tag_set if tag_set else scope.split(",")):
        k, _, v = part.partition(":")
        if v and "*" not in v:
            tags[k] = v
    maps = maps or {}
    return ",".join(sorted((maps.get(g) or (lambda v: v))(tags.get(g, "")).lower() for g in groups)) or "*"


def _space_agg(expr):
    m = re.search(r"\b(avg|sum|min|max):", expr)
    return m.group(1) if m else "avg"


def _collapse(values, agg):
    vals = list(values)
    return {"sum": sum, "min": min, "max": max}.get(agg, lambda v: sum(v) / len(v))(vals)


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


def compare(report_path, mapping=None):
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
                ddv, at = _dd_logs(dd, q, mapping)
            elif m["type"] == "trace-analytics alert":
                ddv, at = _dd_spans(dd, q, mapping)
            else:
                mm = _METRIC_MON.match(q)
                if not mm:
                    rows.append((m["name"], "(not spot-checked: compare reads metric monitors with one time "
                                            "window, log monitors and trace-analytics monitors)", {}, {}))
                    continue
                ddv, at = _dd_metric(dd, mm.group("expr"), mm.group("tagg"), window(mm.group("win")), mapping)
            d0v = _d0(d0, m["promql"], at)
            if list(ddv) == ["*"] and len(d0v) > 1:
                # Datadog answered with one series for the whole scope: compare with all Dash0 groups together
                d0v = {"*": _collapse(d0v.values(), _space_agg(q))}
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
