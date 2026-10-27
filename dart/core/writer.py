"""Write a source's ConvertResult as Dash0 YAML, Terraform and a migration report."""
import json
import os
import shutil
import sys
import tempfile

import yaml

from . import report, terraform, validate as validation
from .assets import slug
from .model import channel_display, channel_id, check_result

KINDS = (("dashboards", "dashboard"), ("check-rules", "alert"), ("synthetic-checks", "synthetic"))
MARKER = report.JSON_NAME   # its `source` field records which source wrote the directory
PENDING = "pending"         # only in the marker publishing puts down first; the full report drops it
STAGING_PREFIX = ".dart-convert-staging-"
REPORT_MD = "migration-report.md"


def default_out(key):
    """Default convert output: one directory per source, so two sources never share a Terraform module."""
    return os.path.join("dash0", key)


class OutputConflict(Exception):
    """The output directory holds converted output this source must not overwrite."""


def _converted_files(out):
    """Files a convert writes and a later convert deletes or rewrites."""
    found = []
    for sub, ext in [(s, ".yaml") for s, _ in KINDS] + [("terraform", ".tf")]:
        d = os.path.join(out, sub)
        if os.path.isdir(d):
            found += [os.path.join(sub, f) for f in sorted(os.listdir(d)) if f.endswith(ext)]
    return found


def _fresh(source):
    return f"Give each source its own --out (the default for `{source.key}` is {default_out(source.key)})."


def _owned_report(marker, source):
    """The report at `marker`; raises OutputConflict unless it is readable and records a source."""
    try:
        with open(marker) as f:
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise OutputConflict(f"cannot read the source from {marker} ({e}). {_fresh(source)}") from None
    owner = doc.get("source") if isinstance(doc, dict) else None
    if not isinstance(owner, str) or not owner:
        raise OutputConflict(f"{marker} does not record which source wrote {os.path.dirname(marker)}. {_fresh(source)}")
    return doc


def check_target(out, source):
    """Raise OutputConflict unless `out` is empty of converted output or holds `source`'s own."""
    marker = os.path.join(out, MARKER)
    if not os.path.exists(marker):
        found = _converted_files(out)
        if found:
            raise OutputConflict(
                f"{out} already holds converted output ({found[0]}, ...) but no {MARKER} saying which source "
                f"wrote it, so converting `{source.key}` there could delete another source's assets. {_fresh(source)}")
        return
    owner = _owned_report(marker, source)["source"]
    if owner != source.key:
        raise OutputConflict(
            f"{out} holds converted `{owner}` output; converting `{source.key}` there would delete it "
            f"(and the next `terraform apply` would destroy the `{owner}` assets in Dash0). {_fresh(source)}")


def check_report(out, source):
    """Raise OutputConflict unless `out` holds a finished convert of `source` (what compare reads)."""
    marker = os.path.join(out, MARKER)
    if not os.path.exists(marker):
        raise OutputConflict(f"no {MARKER} in {out}; run `convert {source.key}` first or pass its --out.")
    doc = _owned_report(marker, source)
    if doc["source"] != source.key:
        raise OutputConflict(f"{out} holds converted `{doc['source']}` output, not `{source.key}`; pass the "
                             f"--out `{source.key}` was converted to (default {default_out(source.key)}).")
    if PENDING in doc:
        raise OutputConflict(f"the last convert into {out} did not finish; re-run `convert {source.key}`.")


GITIGNORE = """\
# Written by dart. The YAML and *.tf files are meant to be committed; these are not.
*-export/
terraform/terraform.tfvars
terraform/*.auto.tfvars
terraform/.terraform/
terraform/*.tfstate
terraform/*.tfstate.*
.dart-convert-staging-*/
"""


def _claim(out, source):
    """Mark `out` as `source`'s before anything in it changes, so a run that dies partway can be re-run."""
    os.makedirs(out, exist_ok=True)
    if not os.path.exists(os.path.join(out, ".gitignore")):   # never replace the user's own
        with open(os.path.join(out, ".gitignore"), "w") as f:
            f.write(GITIGNORE)
    report.write_json(out, {"source": source.key, PENDING: True})


def _yaml(path, doc):
    with open(path, "w") as f:
        yaml.safe_dump(doc, f, sort_keys=False, allow_unicode=True, width=1000)


def _unique(base, used, ident, shared):
    """File / Terraform key for an asset; two assets with the same name must not overwrite each other.

    When several assets share a name (`shared`), every one of them gets its source id as a suffix, so
    the keys do not depend on the order the source listed them in (a re-export must not swap them)."""
    name = base
    if shared and ident not in (None, ""):
        name = f"{base}-{slug(str(ident))}"
    n = 2
    while name in used:
        name, n = f"{base}-{n}", n + 1
    used.add(name)
    return name


def _channel_keys(result):
    """{channel id: Terraform key}. Keys come from the sorted ids, and two ids that fold to the same key
    (`@slack-ops_alerts`, `@slack-ops-alerts`) get `_2`, `_3`, ... instead of overwriting each other."""
    handles = sorted({channel_id(c) for kind in (result.check_rules, result.synthetic_checks)
                      for a in kind for c in a.channels})
    keys, used = {}, set()
    for h in handles:
        base = key = terraform.hcl_key(h.lstrip("@"))
        n = 2
        while key in used:
            key, n = f"{base}_{n}", n + 1
        used.add(key)
        keys[h] = key
    return keys


def _write_kind(assets, out, subdir, label, channels, channel_keys):
    """Write one kind of asset; returns (report entries, Terraform tuples, {file: doc})."""
    reports, tf, docs, used = [], [], {}, set()
    names = [slug(a.name) for a in assets if a.doc is not None]
    for a in assets:
        entry = a.report
        entry.setdefault("name", a.name)
        entry.setdefault("notes", [])
        ch_keys = []
        for c in a.channels:
            k = channel_keys[channel_id(c)]
            channels[k] = c
            ch_keys.append(k)
        if subdir != "dashboards":
            entry["channels"] = a.channels
        if a.doc is not None:
            base = slug(a.name)
            key = _unique(base, used, a.source_id, names.count(base) > 1)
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
    """Convert output in `out`, replaced whole or not at all.

    Everything (YAML, Terraform, validation, report) is built in a staging directory inside `out` first,
    so a failure there leaves the previous output untouched. Publishing then moves the files into place
    under a pending marker: a run that dies while publishing is flagged and can simply be re-run."""
    check_target(out, source)
    check_result(result)
    created = not os.path.lexists(out)
    os.makedirs(out, exist_ok=True)
    for name in os.listdir(out):
        if name.startswith(STAGING_PREFIX):
            print(f"  note: removing {os.path.join(out, name)} left by an interrupted convert", file=sys.stderr)
            shutil.rmtree(os.path.join(out, name))
    stage = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=out)
    try:
        counts = _build(result, source, stage, dataset, run_validation)
        _publish(stage, out, source)
    finally:
        shutil.rmtree(stage, ignore_errors=True)
        if created and not os.listdir(out):
            os.rmdir(out)   # a failed first convert leaves nothing behind
    wc, mc, sc = counts
    print(f"\nWidgets:    {wc['translated']} translated, {wc['approximated']} approximated, {wc['manual']} need review")
    print(f"Alerts:     {mc['translated']} translated, {mc['approximated']} approximated, {mc['manual']} need review")
    print(f"Synthetics: {sc['translated']} translated, {sc['approximated']} approximated, {sc['manual']} need review, "
          f"{sc['skipped']} skipped")
    print(f"Report:     {os.path.join(out, REPORT_MD)}")
    print(f"Terraform:  cd {os.path.join(out, 'terraform')} && terraform init && terraform plan")


def _build(result, source, stage, dataset, run_validation):
    for sub, _ in KINDS:
        os.makedirs(os.path.join(stage, sub))
    channels, keys = {}, _channel_keys(result)
    dash_reports, tf_dash, _ = _write_kind(result.dashboards, stage, "dashboards", "dashboard", channels, keys)
    rule_reports, tf_rules, _ = _write_kind(result.check_rules, stage, "check-rules", "alert", channels, keys)
    syn_reports, tf_syn, syn_docs = _write_kind(result.synthetic_checks, stage, "synthetic-checks", "synthetic",
                                                channels, keys)
    for m in result.messages:
        print(f"  {m}")

    results = {}
    if run_validation:
        results = validation.queries(dash_reports, rule_reports)
        validation.synthetic_checks(syn_reports, syn_docs)

    terraform.write(stage, source, tf_dash, tf_rules, channels, dataset or os.environ.get("DASH0_DATASET"), tf_syn)
    wc, mc = report.write(stage, source, dash_reports, rule_reports, channels, results, syn_reports)
    sc = {k: sum(1 for e in syn_reports if e["status"] == k) for k in ("translated", "approximated", "manual", "skipped")}
    return wc, mc, sc


def _publish(stage, out, source):
    """Move the staged output into `out`. Generated YAML that is no longer produced is removed; other
    files (the user's backend.tf, tfvars, state, notes) are left alone. The report is written last."""
    _claim(out, source)
    for sub in [s for s, _ in KINDS] + ["terraform"]:
        src, dst = os.path.join(stage, sub), os.path.join(out, sub)
        os.makedirs(dst, exist_ok=True)
        new = set(os.listdir(src))
        for name in sorted(new):
            os.replace(os.path.join(src, name), os.path.join(dst, name))
        if sub != "terraform":
            for name in os.listdir(dst):
                if name.endswith(".yaml") and name not in new:
                    os.remove(os.path.join(dst, name))
    os.replace(os.path.join(stage, REPORT_MD), os.path.join(out, REPORT_MD))
    os.replace(os.path.join(stage, report.JSON_NAME), os.path.join(out, report.JSON_NAME))
