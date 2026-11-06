"""Migration report: what moved, what was approximated, what needs a human."""
import json
import os
from collections import Counter

from .model import channel_display

JSON_NAME = "migration-report.json"
ICON = {"translated": "✅", "approximated": "🟡", "manual": "🔴", "skipped": "⏭️"}


def write_json(out_dir, doc, **kw):
    """Write the JSON report whole or not at all: an interrupted write leaves the previous one in place."""
    path = os.path.join(out_dir, JSON_NAME)
    tmp = path + ".tmp"
    with open(tmp, "w") as f:
        json.dump(doc, f, **kw)
    os.replace(tmp, path)


def write(out_dir, source, dash_reports, rule_reports, channels, validation=None, syn_reports=()):
    validation = validation or {}
    syn_reports = list(syn_reports)
    os.makedirs(out_dir, exist_ok=True)
    write_json(out_dir, {"source": source.key, "dashboards": dash_reports, "alerts": rule_reports,
                         "synthetics": syn_reports, "channels": channels, "validation": validation}, indent=2)

    widgets = [w for d in dash_reports for w in d["widgets"]]
    wc = Counter(w["status"] for w in widgets)
    mc = Counter(m["status"] for m in rule_reports)
    L = [f"# {source.display} → Dash0 migration report", ""]
    L += ["| | Total | ✅ Translated | 🟡 Approximated | 🔴 Needs review |", "|---|---|---|---|---|",
          f"| Dashboards | {len(dash_reports)} | | | |",
          f"| Widgets | {len(widgets)} | {wc['translated']} | {wc['approximated']} | {wc['manual']} |",
          f"| Alerts | {len(rule_reports)} | {mc['translated']} | {mc['approximated']} | {mc['manual']} |"]
    sc = Counter(e["status"] for e in syn_reports)
    L += [f"| Synthetic tests | {len(syn_reports)} | {sc['translated']} | {sc['approximated']} | {sc['manual']} |", ""]
    if sc["skipped"]:
        n = sc["skipped"]
        L += [f"Skipped: {n} browser test{'' if n == 1 else 's'} (Dash0 synthetic checks do not support browser tests yet).", ""]
    if validation:
        vc = Counter(v["result"] for v in validation.values())
        L += [f"**Validated against Dash0:** {vc['data']} queries return data, {vc['empty']} parse but return "
              f"no data yet, {vc['error']} rejected.", ""]
    L += ["Legend: ✅ same semantics · 🟡 works, small semantic difference noted · 🔴 placeholder created, "
          "a human should finish it", ""]

    L += ["## Notification channels", ""]
    if channels:
        L += ["| Channel | Dash0 channel type | Terraform key |", "|---|---|---|"]
        for k, c in sorted(channels.items()):
            L.append(f"| `{channel_display(c)}` | {c['type']} | `{k}` |")
        L += ["", "Set the secrets in `terraform/terraform.tfvars` (see the `.example`).", ""]
    else:
        L += [f"None found in {source.channels_from}.", ""]

    L += ["## Alerts → check rules", ""]
    for m in rule_reports:
        L.append(f"### {ICON[m['status']]} {m['name']}")
        query = f": `{m['query']}`" if m["query"] else ""   # issue, cron and workflow entries may have none
        L.append(f"{source.display} ({m['type']}){query}  ")
        if m.get("promql"):
            v = validation.get(m.get("promql_validate") or "", {})
            L.append(f"Dash0: `{m['promql']}` {_vbadge(v)}")
        if m.get("channels"):
            L[-1] = L[-1].rstrip() + "  "   # a line break before the channels line
            names = ", ".join(f"`{channel_display(c)}`" for c in m["channels"])
            # the writer sets `file` exactly when there is a Dash0 document, so only then is routing wired
            L.append(f"Channels: {names}" if "file" in m else f"Would route to: {names} (no Dash0 rule created)")
        for n in m["notes"]:
            L.append(f"- {n}")
        L.append("")

    if syn_reports:
        L += ["## Synthetic tests → synthetic checks", "",
              f"| Test | {source.display} type | Status | Dash0 schedule | Test run in Dash0 | Notes |", "|---|---|---|---|---|---|"]
        for e in syn_reports:
            d = e.get("dash0") or {}
            sched = f"every {d['interval']} from {', '.join(d['locations'])}" if d else ""
            v = e.get("validation") or {}
            run = ""
            if v.get("result") == "passed":
                run = f"✔ passed ({v['location']}, HTTP {v['status_code']}, {v['duration_ms']} ms)"
            elif v.get("result") == "skipped":
                run = f"not run: {v.get('reason')}"
            elif v:
                run = "✖ " + "; ".join(v.get("failed") or [str(v.get("error"))])
            L.append(f"| {e['name']} | {e['type']} | {ICON[e['status']]} | {sched} | {run} | {'<br>'.join(e['notes'])} |")
        L.append("")

    L += ["## Dashboards", ""]
    for d in dash_reports:
        L.append(f"### {d['name']}  →  `dashboards/{d['file']}`")
        L += ["| Widget | Type | Status | Notes |", "|---|---|---|---|"]
        for w in d["widgets"]:
            notes = "<br>".join(w["notes"]) or ""
            vals = [validation.get(q.get("validate") or "", {}) for q in w["queries"]]
            badges = " ".join(_vbadge(v) for v in vals if v)
            L.append(f"| {w['widget']} | {w['type']} | {ICON[w['status']]} {badges} | {notes} |")
        L.append("")
        L.append("<details><summary>Query translations</summary>\n")
        for w in d["widgets"]:
            for q in w["queries"]:
                L.append(f"- **{w['widget']}**  \n  {source.display}: `{q['source']}`  \n  Dash0: `{q['promql']}`")
        L.append("\n</details>\n")
    with open(os.path.join(out_dir, "migration-report.md"), "w") as f:
        f.write("\n".join(L))
    return wc, mc


def _vbadge(v):
    if not v:
        return ""
    badge = {"data": "· ✔ returns data", "empty": "· ∅ no data yet", "error": f"· ✖ {v.get('error', '')}"}[v["result"]]
    # a dashboard variable without a default was left out, so the check ran across every value of it
    return badge + (f" (checked without {', '.join(v['without'])})" if v.get("without") else "")
