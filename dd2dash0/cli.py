"""
dd2dash0: migrate Datadog dashboards and monitors to Dash0, as Terraform.

  dd2dash0 export   --out bundle/                  pull dashboards, monitors, metric metadata from Datadog
  dd2dash0 convert  --bundle bundle/ --out out/    write Perses dashboards, check rules, Terraform, report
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


# --------------------------------------------------------------------- export
def cmd_export(args):
    dd = Datadog()
    os.makedirs(os.path.join(args.out, "dashboards"), exist_ok=True)
    summaries = dd.dashboards()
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
    mons = dd.monitors(args.monitor_tags)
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
    return args.out


# -------------------------------------------------------------------- convert
def _yaml(path, doc):
    with open(path, "w") as f:
        yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)


def _for_validation(expr):
    e = re.sub(r"\s*(>=|<=|>|<|==|!=)\s*\$__threshold\s*$", "", expr)
    e = e.replace("$__interval", "5m").replace("$__rate_interval", "5m").replace("$__range", "1h")
    e = re.sub(r",\s*\$\w+", "", e)
    e = re.sub(r"\{\s*\$\w+\s*,?\s*", "{", e)
    return e


def cmd_convert(args):
    mapping = Mapping(args.mapping)
    types_path = os.path.join(args.bundle, "metric-types.json")
    types = json.load(open(types_path)) if os.path.exists(types_path) else {}
    out = args.out
    for sub in ("dashboards", "check-rules"):
        os.makedirs(os.path.join(out, sub), exist_ok=True)
        for f in os.listdir(os.path.join(out, sub)):
            if f.endswith(".yaml"):
                os.remove(os.path.join(out, sub, f))

    dconv = DashboardConverter(mapping, types, args.dataset)
    dash_reports, tf_dash = [], []
    ddir = os.path.join(args.bundle, "dashboards")
    for fn in sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []:
        dd = json.load(open(os.path.join(ddir, fn)))
        doc, widgets = dconv.convert(dd)
        name = f"{slug(dd['title'])}.yaml"
        _yaml(os.path.join(out, "dashboards", name), doc)
        tf_dash.append((slug(dd["title"]), name))
        dash_reports.append({"title": dd["title"], "id": dd.get("id"), "file": name, "widgets": widgets})
        print(f"  dashboard  {dd['title']}  ->  dashboards/{name}")

    mconv = MonitorConverter(mapping, types, args.dataset)
    mon_reports, tf_rules, channels = [], [], {}
    mons = json.load(open(os.path.join(args.bundle, "monitors.json"))) if os.path.exists(
        os.path.join(args.bundle, "monitors.json")) else []
    for mon in mons:
        doc, entry = mconv.convert(mon)
        ch_keys = []
        for c in entry["channels"]:
            k = terraform.hcl_key(c["handle"].lstrip("@"))
            channels[k] = c
            ch_keys.append(k)
        if doc:
            name = f"{slug(mon['name'])}.yaml"
            _yaml(os.path.join(out, "check-rules", name), doc)
            tf_rules.append((slug(mon["name"]), name, ch_keys))
            entry["file"] = name
        mon_reports.append(entry)
        print(f"  monitor    {mon['name']}  ->  {entry['status']}")

    validation = {}
    if args.validate:
        validation = validate(dash_reports, mon_reports)

    tfdir = terraform.write(out, tf_dash, tf_rules, channels, args.dataset or os.environ.get("DASH0_DATASET"))
    wc, mc = report.write(out, dash_reports, mon_reports, channels, validation)
    print(f"\nWidgets:  {wc['translated']} translated, {wc['approximated']} approximated, {wc['manual']} need review")
    print(f"Monitors: {mc['translated']} translated, {mc['approximated']} approximated, {mc['manual']} need review")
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


def cmd_migrate(args):
    args.bundle = os.path.join(args.out, "datadog-export")
    print("Exporting from Datadog")
    args.out, out = args.bundle, args.out
    cmd_export(args)
    args.out = out
    print("\nConverting")
    cmd_convert(args)


def cmd_compare(args):
    from .compare import compare
    compare(os.path.join(args.out, "migration-report.json"))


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

    def common_convert(sp):
        sp.add_argument("--mapping", help="YAML overriding tag / host-metric / APM mappings")
        sp.add_argument("--dataset", help="Dash0 dataset for the Terraform default (else $DASH0_DATASET)")
        sp.add_argument("--validate", action="store_true", help="run every translated query against Dash0")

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

    cp = sub.add_parser("compare", help="evaluate each monitor in Datadog and its check rule in Dash0, side by side")
    cp.add_argument("--out", default="dash0")

    args = p.parse_args(argv)
    {"export": cmd_export, "convert": cmd_convert, "migrate": cmd_migrate, "compare": cmd_compare}[args.cmd](args)


if __name__ == "__main__":
    sys.exit(main())
