"""
dd2dash0: migrate Datadog dashboards, monitors and HTTP synthetic tests to Dash0, as Terraform.

  dd2dash0 export   --out bundle/                  pull dashboards, monitors, synthetic tests, metric metadata
  dd2dash0 convert  --bundle bundle/ --out out/    write dashboards, check rules, synthetic checks, Terraform, report
  dd2dash0 migrate  --out out/ --validate          export + convert + validate in one go
  dd2dash0 compare  --out out/                     spot-check monitor values: Datadog vs Dash0, right now

Credentials come from the environment or a .env file:
  DD_SITE, DD_API_KEY, DD_APP_KEY                  (read-only scopes are enough)
  DASH0_API_URL, DASH0_AUTH_TOKEN, DASH0_DATASET   (only for --validate)
"""
import argparse
import json
import os
import re
import sys

import yaml

from . import report, terraform
from .clients import Dash0, Datadog
from .dashboards import DashboardConverter, slug
from .env import load_env
from .mapping import Mapping
from .monitors import MonitorConverter
from .synthetics import SyntheticsConverter


# --------------------------------------------------------------------- export
def cmd_export(args):
    dd = Datadog()
    os.makedirs(os.path.join(args.out, "dashboards"), exist_ok=True)
    for f in os.listdir(os.path.join(args.out, "dashboards")):
        os.remove(os.path.join(args.out, "dashboards", f))
    summaries = [] if args.no_dashboards else dd.dashboards()
    filters = [f.lower() for f in args.dashboard_filter or []]
    ids = [i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()]
    if filters or ids:
        # a dashboard is exported when it matches ANY title filter or ANY id
        summaries = [d for d in summaries
                     if d["id"] in ids or any(f in d["title"].lower() for f in filters)]
        missing = set(ids) - {d["id"] for d in summaries}
        for i in sorted(missing):
            print(f"  warning: dashboard id {i} not found in Datadog", file=sys.stderr)
    queries = []
    for s in summaries:
        d = dd.dashboard(s["id"])
        with open(os.path.join(args.out, "dashboards", f"{s['id']}.json"), "w") as f:
            json.dump(d, f, indent=2)
        queries.append(json.dumps(d))
        print(f"  dashboard {s['id']}  {s['title']}")
    mons = [] if args.no_monitors else dd.monitors(args.monitor_tags)
    with open(os.path.join(args.out, "monitors.json"), "w") as f:
        json.dump(mons, f, indent=2)
    print(f"  {len(mons)} monitors")
    queries += [m.get("query", "") for m in mons]

    names = set()
    for q in queries:
        names.update(re.findall(r"(?:avg|sum|min|max|count|p\d+):([A-Za-z_][\w.]*)\{", q))
        names.update(re.findall(r"(?<![\w.:])([a-z_][\w]*\.[\w.]+)\{", q))
    types = {}
    for n in sorted(names):
        meta = dd.metric_metadata(n)
        if meta.get("type"):
            types[n] = meta["type"]
    with open(os.path.join(args.out, "metric-types.json"), "w") as f:
        json.dump(types, f, indent=2, sort_keys=True)
    print(f"  metadata for {len(types)}/{len(names)} metrics")
    export_synthetics(dd, args)
    return args.out


def export_synthetics(dd, args):
    sdir = os.path.join(args.out, "synthetics")
    os.makedirs(sdir, exist_ok=True)
    for f in os.listdir(sdir):
        os.remove(os.path.join(sdir, f))
    if args.no_synthetics:
        return
    tests = dd.synthetic_tests()
    filters = [f.lower() for f in args.synthetic_filter or []]
    tags = [t.strip() for t in (args.synthetic_tags or "").split(",") if t.strip()]
    if filters:
        tests = [t for t in tests if any(f in t["name"].lower() for f in filters)]
    if tags:
        tests = [t for t in tests if set(tags) <= set(t.get("tags") or [])]
    for t in tests:
        full = dd.synthetic_test(t) if t.get("type") in ("api", "browser") else t
        with open(os.path.join(sdir, f"{t['public_id']}.json"), "w") as f:
            json.dump(full, f, indent=2)
        print(f"  synthetic {t['public_id']}  {t.get('type')}/{t.get('subtype', '-')}  {t['name']}")
    print(f"  {len(tests)} synthetic tests")


# -------------------------------------------------------------------- convert
def _load_json(path, default=None):
    if default is not None and not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def _yaml(path, doc):
    with open(path, "w") as f:
        yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)


def _unique(base, used, ident):
    """File / Terraform key for an asset; two Datadog assets with the same name must not overwrite each other."""
    name = base
    if name in used:
        name = f"{base}-{slug(str(ident))}" if ident not in (None, "") else base
        n = 2
        while name in used:
            name, n = f"{base}-{n}", n + 1
    used.add(name)
    return name


def _renamed(entry, doc, key, base):
    doc["metadata"]["name"] = key
    if key != base:
        entry.setdefault("notes", []).append(f"another asset has the same name; written as `{key}.yaml`")
        print(f"  note: name `{base}` already used, written as `{key}`")


def _for_validation(expr):
    e = re.sub(r"\s*(>=|<=|>|<|==|!=)\s*\$__threshold\s*$", "", expr)
    e = e.replace("$__interval", "5m").replace("$__rate_interval", "5m").replace("$__range", "1h")
    e = re.sub(r",\s*\$\w+", "", e)
    e = re.sub(r"\{\s*\$\w+\s*,?\s*", "{", e)
    return e


def cmd_convert(args):
    mapping = Mapping(args.mapping)
    types_path = os.path.join(args.bundle, "metric-types.json")
    types = _load_json(types_path, {})
    out = args.out
    for sub in ("dashboards", "check-rules", "synthetic-checks"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
        for f in os.listdir(os.path.join(out, sub)):
            if f.endswith(".yaml"):
                os.remove(os.path.join(out, sub, f))

    dconv = DashboardConverter(mapping, types, args.dataset)
    dash_reports, tf_dash = [], []
    ddir = os.path.join(args.bundle, "dashboards")
    used = set()
    for fn in sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []:
        dd = _load_json(os.path.join(ddir, fn))
        doc, widgets = dconv.convert(dd)
        key = _unique(slug(dd["title"]), used, dd.get("id"))
        rep = {"title": dd["title"], "id": dd.get("id"), "file": f"{key}.yaml", "widgets": widgets}
        _renamed(rep, doc, key, slug(dd["title"]))
        name = f"{key}.yaml"
        _yaml(os.path.join(out, "dashboards", name), doc)
        tf_dash.append((key, name))
        dash_reports.append(rep)
        print(f"  dashboard  {dd['title']}  ->  dashboards/{name}")

    mconv = MonitorConverter(mapping, types, args.dataset)
    mon_reports, tf_rules, channels, used_rules = [], [], {}, set()
    mons = _load_json(os.path.join(args.bundle, "monitors.json"), [])
    for mon in mons:
        if mon.get("type") == "synthetics alert":
            # Datadog creates one of these per synthetic test; the test itself is migrated below
            print(f"  monitor    {mon['name']}  ->  migrated with its synthetic test")
            continue
        doc, entry = mconv.convert(mon)
        ch_keys = []
        for c in entry["channels"]:
            k = terraform.hcl_key(c["handle"].lstrip("@"))
            channels[k] = c
            ch_keys.append(k)
        if doc:
            key = _unique(slug(mon["name"]), used_rules, mon.get("id"))
            _renamed(entry, doc, key, slug(mon["name"]))
            name = f"{key}.yaml"
            _yaml(os.path.join(out, "check-rules", name), doc)
            tf_rules.append((key, name, ch_keys))
            entry["file"] = name
        mon_reports.append(entry)
        print(f"  monitor    {mon['name']}  ->  {entry['status']}")

    sconv = SyntheticsConverter()
    syn_reports, tf_syn, syn_docs, used_syn = [], [], {}, set()
    sdir = os.path.join(args.bundle, "synthetics")
    for fn in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
        test = _load_json(os.path.join(sdir, fn))
        doc, entry = sconv.convert(test)
        ch_keys = []
        for c in entry["channels"]:
            k = terraform.hcl_key(c["handle"].lstrip("@"))
            channels[k] = c
            ch_keys.append(k)
        if doc:
            key = _unique(slug(test["name"]), used_syn, test.get("public_id"))
            _renamed(entry, doc, key, slug(test["name"]))
            name = f"{key}.yaml"
            _yaml(os.path.join(out, "synthetic-checks", name), doc)
            tf_syn.append((key, name, ch_keys,
                           {"basic_auth": bool(entry.get("needs_password")), "live": bool(entry.get("live"))}))
            entry["file"] = name
            syn_docs[name] = doc
        syn_reports.append(entry)
        print(f"  synthetic  {test['name']}  ->  {entry['status']}")

    validation = {}
    if args.validate:
        validation = validate(dash_reports, mon_reports)
        validate_synthetics(syn_reports, syn_docs)

    tfdir = terraform.write(out, tf_dash, tf_rules, channels, args.dataset or os.environ.get("DASH0_DATASET"), tf_syn)
    wc, mc = report.write(out, dash_reports, mon_reports, channels, validation, syn_reports)
    print(f"\nWidgets:  {wc['translated']} translated, {wc['approximated']} approximated, {wc['manual']} need review")
    print(f"Monitors: {mc['translated']} translated, {mc['approximated']} approximated, {mc['manual']} need review")
    sc = {k: sum(1 for e in syn_reports if e["status"] == k) for k in ("translated", "approximated", "manual", "skipped")}
    print(f"Synthetics: {sc['translated']} translated, {sc['approximated']} approximated, {sc['manual']} need review, "
          f"{sc['skipped']} skipped")
    print(f"Report:   {os.path.join(out, 'migration-report.md')}")
    print(f"Terraform: cd {tfdir} && terraform init && terraform plan")


def validate(dash_reports, mon_reports):
    d0 = Dash0()
    results = {}

    def check(expr):
        v = _for_validation(expr)
        if v not in results:
            ok, n, err = d0.query(v)
            results[v] = {"result": "error" if not ok else ("data" if n else "empty"), "series": n, "error": err}
        return v

    print("\nValidating translated PromQL against Dash0 ...")
    for d in dash_reports:
        for w in d["widgets"]:
            for q in w["queries"]:
                if not q["promql"].startswith("LogTable"):
                    q["validate"] = check(q["promql"])
    for m in mon_reports:
        if m.get("promql"):
            m["promql_validate"] = check(m["promql"])
    bad = {k: v for k, v in results.items() if v["result"] == "error"}
    for k, v in bad.items():
        print(f"  ✖ {v['error']}\n    {k}")
    return results


def validate_synthetics(syn_reports, docs):
    """Run each converted check once through Dash0's test endpoint, without creating it."""
    if not docs:
        return
    d0 = Dash0()
    print("Test-running converted synthetic checks in Dash0 ...")
    for e in syn_reports:
        doc = docs.get(e.get("file"))
        if not doc:
            continue
        att, err = d0.test_synthetic_check(doc)
        if err:
            e["validation"] = {"result": "error", "error": err}
        else:
            failed = [f.get("explanation", "") for f in att.get("failedCriticalAssertions") or []]
            e["validation"] = {
                "result": "passed" if not failed and not att.get("errorType") else "failed",
                "location": att.get("location"), "status_code": att.get("statusCode"),
                "duration_ms": round((att.get("duration") or 0) / 1e6),
                "passed": len(att.get("passedCriticalAssertions") or []), "failed": failed,
                "error": att.get("errorMessage") or att.get("errorType")}
        v = e["validation"]
        print(f"  {'✔' if v['result'] == 'passed' else '✖'} {e['test']}: {v['result']}"
              + (f" ({v['location']}, HTTP {v['status_code']}, {v['duration_ms']} ms)" if v.get("location") else "")
              + ("".join(f"\n      {x}" for x in v.get("failed") or []) if v["result"] != "passed" else ""))


def cmd_migrate(args):
    args.bundle = os.path.join(args.out, "datadog-export")
    print("Exporting from Datadog")
    args.out, out = args.bundle, args.out
    cmd_export(args)
    args.out = out
    print("\nConverting")
    cmd_convert(args)


def cmd_compare(args):
    from .compare import compare, compare_synthetics
    compare(os.path.join(args.out, "migration-report.json"))
    compare_synthetics(os.path.join(args.out, "migration-report.json"))


def main(argv=None):
    load_env()
    p = argparse.ArgumentParser(prog="dd2dash0", description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    sub = p.add_subparsers(dest="cmd", required=True)

    def common_export(sp):
        sp.add_argument("--dashboard-filter", action="append", metavar="TEXT",
                        help="only dashboards whose title contains TEXT (case-insensitive); repeat for several")
        sp.add_argument("--dashboard-id", action="append", metavar="ID",
                        help="only these dashboard ids (e.g. abc-123-xyz); repeat or comma-separate. "
                             "Combined with --dashboard-filter, a dashboard matching either is exported")
        sp.add_argument("--monitor-tags", help="only monitors with these tags, e.g. team:payments (a monitor must carry all of them)")
        sp.add_argument("--synthetic-filter", action="append", metavar="TEXT",
                        help="only synthetic tests whose name contains TEXT; repeat for several")
        sp.add_argument("--synthetic-tags", help="only synthetic tests with all of these tags, e.g. team:web,env:prod")
        sp.add_argument("--no-dashboards", action="store_true", help="skip dashboards")
        sp.add_argument("--no-monitors", action="store_true", help="skip monitors")
        sp.add_argument("--no-synthetics", action="store_true", help="skip synthetic tests")

    def common_convert(sp):
        sp.add_argument("--mapping", help="YAML overriding tag / host-metric / APM mappings")
        sp.add_argument("--dataset", help="Dash0 dataset for the Terraform default (else $DASH0_DATASET)")
        sp.add_argument("--validate", action="store_true",
                        help="run every translated query against Dash0 and test-run each synthetic check once")

    e = sub.add_parser("export", help="export dashboards + monitors from Datadog")
    e.add_argument("--out", default="datadog-export")
    common_export(e)
    c = sub.add_parser("convert", help="convert an export into Dash0 YAML + Terraform")
    c.add_argument("--bundle", default="datadog-export")
    c.add_argument("--out", default="dash0")
    common_convert(c)
    m = sub.add_parser("migrate", help="export + convert in one go")
    m.add_argument("--out", default="dash0")
    common_export(m)
    common_convert(m)

    cp = sub.add_parser("compare", help="evaluate each monitor and synthetic test in Datadog and Dash0, side by side")
    cp.add_argument("--out", default="dash0")

    args = p.parse_args(argv)
    {"export": cmd_export, "convert": cmd_convert, "migrate": cmd_migrate, "compare": cmd_compare}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
