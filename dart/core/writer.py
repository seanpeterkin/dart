"""Write a source's ConvertResult as Dash0 YAML, Terraform and a migration report."""
import os

import yaml

from . import report, terraform, validate as validation
from .assets import slug

KINDS = (("dashboards", "dashboard"), ("check-rules", "alert"), ("synthetic-checks", "synthetic"))


def _yaml(path, doc):
    with open(path, "w") as f:
        yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)


def _unique(base, used, ident):
    """File / Terraform key for an asset; two assets with the same name must not overwrite each other."""
    name = base
    if name in used:
        name = f"{base}-{slug(str(ident))}" if ident not in (None, "") else base
        n = 2
        while name in used:
            name, n = f"{base}-{n}", n + 1
    used.add(name)
    return name


def _write_kind(assets, out, subdir, label, channels):
    """Write one kind of asset; returns (report entries, Terraform tuples, {file: doc})."""
    reports, tf, docs, used = [], [], {}, set()
    for a in assets:
        entry = a.report
        entry.setdefault("name", a.name)
        entry.setdefault("notes", [])
        ch_keys = []
        for c in a.channels:
            k = terraform.hcl_key(c["handle"].lstrip("@"))
            channels[k] = c
            ch_keys.append(k)
        if subdir != "dashboards":
            entry["channels"] = a.channels
        if a.doc is not None:
            base = slug(a.name)
            key = _unique(base, used, a.source_id)
            a.doc["metadata"]["name"] = key
            if key != base:
                entry["notes"].append(f"another asset has the same name; written as `{key}.yaml`")
                print(f"  note: name `{base}` already used, written as `{key}`")
            fname = f"{key}.yaml"
            _yaml(os.path.join(out, subdir, fname), a.doc)
            entry["file"] = fname
            docs[fname] = a.doc
            if subdir == "dashboards":
                tf.append((key, fname))
            elif subdir == "check-rules":
                tf.append((key, fname, ch_keys))
            else:
                tf.append((key, fname, ch_keys, dict(a.terraform)))
        reports.append(entry)
        where = f"{subdir}/{entry['file']}" if subdir == "dashboards" and "file" in entry else entry.get("status", "")
        print(f"  {label:10s} {a.name}  ->  {where}")
    return reports, tf, docs


def write(result, source, out, dataset=None, run_validation=False):
    for sub, _ in KINDS:
        os.makedirs(os.path.join(out, sub), exist_ok=True)
        for f in os.listdir(os.path.join(out, sub)):
            if f.endswith(".yaml"):
                os.remove(os.path.join(out, sub, f))

    channels = {}
    dash_reports, tf_dash, _ = _write_kind(result.dashboards, out, "dashboards", "dashboard", channels)
    rule_reports, tf_rules, _ = _write_kind(result.check_rules, out, "check-rules", "alert", channels)
    syn_reports, tf_syn, syn_docs = _write_kind(result.synthetic_checks, out, "synthetic-checks", "synthetic", channels)
    for m in result.messages:
        print(f"  {m}")

    results = {}
    if run_validation:
        results = validation.queries(dash_reports, rule_reports)
        validation.synthetic_checks(syn_reports, syn_docs)

    tfdir = terraform.write(out, source, tf_dash, tf_rules, channels,
                            dataset or os.environ.get("DASH0_DATASET"), tf_syn)
    wc, mc = report.write(out, source, dash_reports, rule_reports, channels, results, syn_reports)
    sc = {k: sum(1 for e in syn_reports if e["status"] == k) for k in ("translated", "approximated", "manual", "skipped")}
    print(f"\nWidgets:    {wc['translated']} translated, {wc['approximated']} approximated, {wc['manual']} need review")
    print(f"Alerts:     {mc['translated']} translated, {mc['approximated']} approximated, {mc['manual']} need review")
    print(f"Synthetics: {sc['translated']} translated, {sc['approximated']} approximated, {sc['manual']} need review, "
          f"{sc['skipped']} skipped")
    print(f"Report:     {os.path.join(out, 'migration-report.md')}")
    print(f"Terraform:  cd {tfdir} && terraform init && terraform plan")
