"""Datadog dashboard JSON -> Dash0 Perses dashboard YAML."""
import re

from . import ddquery as dq
from .logs import logs_selector, logtable_filters
from .mapping import to_label

DD_COLS = 12   # Datadog grid width
P_COLS = 24    # Perses grid width
UNSUPPORTED_WIDGETS = {
    "hostmap": "Host maps have no Dash0 panel; use the Dash0 Infrastructure view (Resources) instead",
    "slo": "SLO widgets need the SLO itself migrated first (dash0_slo resource)",
    "alert_graph": "Alert graphs reference a monitor id; open the migrated check rule instead",
    "alert_value": "Alert values reference a monitor id; open the migrated check rule instead",
    "check_status": "Service checks are an Agent concept with no OTel equivalent",
    "manage_status": "Monitor summary lists are replaced by Dash0 Alerting",
    "trace_service": "Use the Dash0 Services view, which shows this for every service automatically",
    "servicemap": "Use the Dash0 service map",
    "event_stream": "Datadog events have no direct equivalent; send them as OTel logs",
    "event_timeline": "Datadog events have no direct equivalent; send them as OTel logs",
    "iframe": "iframes are not supported in Dash0 dashboards",
    "image": "images are not supported in Dash0 dashboards",
    "funnel": "RUM funnels need the Dash0 Web SDK",
    "list_stream": "List streams are replaced by the Dash0 Spans / Logs explorers",
    "topology_map": "Use the Dash0 service map",
}


def slug(s, maxlen=60):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return (s[:maxlen].strip("-")) or "untitled"


class DashboardConverter:
    def __init__(self, mapping, metric_types, dataset=None, folder="/Migrated from Datadog"):
        self.mapping = mapping
        self.metric_types = metric_types
        self.dataset = dataset
        self.folder = folder if folder.startswith("/") else "/" + folder

    # ------------------------------------------------------------------ public
    def convert(self, dd):
        self.panels, self.report, self.layouts = {}, [], []
        self.template_vars = {tv["name"]: tv for tv in dd.get("template_variables") or []}
        free = dd.get("layout_type") == "free"
        top_items = []
        auto = _AutoLayout()
        for w in dd.get("widgets", []):
            d = w.get("definition", {})
            if d.get("type") == "group":
                items, gauto = [], _AutoLayout()
                for cw in d.get("widgets", []):
                    pid = self._panel(cw, d.get("title"))
                    if pid:
                        items.append(self._place(pid, cw, gauto, False))
                self.layouts.append(_grid(items, d.get("title") or "Group"))
                continue
            pid = self._panel(w, None)
            if pid:
                top_items.append(self._place(pid, w, auto, free))
        if top_items:
            self.layouts.insert(0, _grid(top_items, None))

        title = dd.get("title", "Untitled")
        doc = {
            "apiVersion": "perses.dev/v1alpha1",
            "kind": "PersesDashboard",
            "metadata": {
                "name": slug(title),
                "annotations": {"dash0.com/folder-path": self.folder},
                "labels": {"migrated-from": "datadog", "datadog-dashboard-id": str(dd.get("id", ""))},
            },
            "spec": {
                "display": {"name": title, "description": _desc(dd)},
                "duration": "1h",
                "variables": [self._variable(tv) for tv in dd.get("template_variables") or []],
                "layouts": self.layouts,
                "panels": self.panels,
            },
        }
        if not doc["spec"]["variables"]:
            del doc["spec"]["variables"]
        return doc, self.report

    # ----------------------------------------------------------------- variables
    def _variable(self, tv):
        attr = self.mapping.attr(tv.get("prefix") or tv["name"])
        default = tv.get("default") or (tv.get("defaults") or ["*"])[0]
        spec = {"name": tv["name"], "attributeKey": attr, "display": {"name": tv["name"]}}
        if default and default != "*":
            spec.update({"operator": "is", "values": [default]})
        else:
            spec.update({"operator": "is_set", "values": []})
        return {"kind": "Dash0FilterVariable", "spec": spec}

    # -------------------------------------------------------------------- panels
    def _panel(self, w, group):
        d = w.get("definition", {})
        t = d.get("type")
        title = d.get("title") or (t.replace("_", " ").title() if t else "Panel")
        pid = self._pid(title)
        entry = {"widget": title, "type": t, "group": group, "status": "translated", "notes": [], "queries": []}
        self.report.append(entry)
        try:
            panel = self._build(t, d, entry)
        except dq.TranslationError as e:
            entry["status"] = "manual"
            entry["notes"].append(f"query not parseable: {e}")
            panel = _markdown(title, f"**Not migrated automatically.** {e}\n\nOriginal Datadog definition type: `{t}`")
        if panel is None:
            return None
        self.panels[pid] = panel
        entry["panel_id"] = pid
        return pid

    def _pid(self, title):
        base = slug(title, 40)
        pid, n = base, 2
        while pid in self.panels:
            pid, n = f"{base}-{n}", n + 1
        return pid

    def _build(self, t, d, entry):
        title = d.get("title") or ""
        if t in ("note", "free_text"):
            text = d.get("content") or d.get("text") or ""
            return _markdown(title or "Note", text)
        if t in UNSUPPORTED_WIDGETS:
            entry["status"] = "manual"
            entry["notes"].append(UNSUPPORTED_WIDGETS[t])
            return _markdown(title or t, f"**Datadog `{t}` widget not migrated.**\n\n{UNSUPPORTED_WIDGETS[t]}.")
        if t == "log_stream":
            return self._log_stream(d, entry)
        if t in ("timeseries", "query_value", "toplist", "query_table", "sunburst", "change", "heatmap",
                 "distribution", "scatterplot", "geomap", "treemap"):
            queries = self._requests(d, entry, t)
            if not queries and entry["status"] == "manual":
                return _markdown(title or t, "**Not migrated automatically.**\n\n" + "\n".join(f"- {n}" for n in entry["notes"]))
            plugin = self._plugin(t, d, entry)
            if t == "query_value" and plugin["spec"]["calculation"] == "sum" and any(
                    "/" in q["datadog"].split("where")[0] for q in entry["queries"]):
                # a ratio of sums is not the sum of per-interval ratios
                plugin["spec"]["calculation"] = "mean"
                entry["notes"].append("ratio over the whole window shown as the mean of per-interval ratios")
                if entry["status"] == "translated":
                    entry["status"] = "approximated"
            return {"kind": "Panel", "spec": {"display": {"name": title}, "plugin": plugin, "queries": queries}}
        entry["status"] = "manual"
        entry["notes"].append(f"widget type `{t}` is not supported by the converter")
        return _markdown(title or t, f"**Datadog `{t}` widget not migrated.**")

    def _plugin(self, t, d, entry):
        if t == "timeseries":
            disp = "line"
            for r in d.get("requests", []):
                if r.get("display_type") == "bars":
                    disp = "bar"
            spec = {"legend": {"mode": "table", "position": "bottom", "values": ["mean", "max", "last"]}}
            if disp == "bar":
                spec["visual"] = {"display": "bar"}
            return {"kind": "TimeSeriesChart", "spec": spec}
        if t == "query_value":
            agg = (d.get("requests") or [{}])[0]
            agg = agg.get("aggregator") or (agg.get("queries") or [{}])[0].get("aggregator") or "avg"
            calc = {"avg": "mean", "sum": "sum", "last": "last-number", "max": "max", "min": "min",
                    "percentile": "last-number", "area": "sum"}.get(agg, "last-number")
            return {"kind": "StatChart", "spec": {"calculation": calc, "format": {
                "unit": "decimal", "decimalPlaces": d.get("precision", 2), "shortValues": True}}}
        if t in ("toplist", "query_table", "change"):
            if t == "change":
                entry["status"] = "approximated" if entry["status"] == "translated" else entry["status"]
                entry["notes"].append("change widget shown as a table of current values")
            return {"kind": "TimeSeriesTable", "spec": {"format": {"unit": "decimal", "decimalPlaces": 2}}}
        if t == "sunburst":
            return {"kind": "PieChart", "spec": {"calculation": "sum", "format": {"unit": "decimal", "shortValues": True}}}
        if t in ("heatmap", "distribution"):
            entry["status"] = "approximated" if entry["status"] == "translated" else entry["status"]
            entry["notes"].append(f"{t} rendered as p50/p95/p99 lines (Dash0HeatmapChart needs a histogram query)")
            return {"kind": "TimeSeriesChart", "spec": {"legend": {"mode": "list", "position": "bottom"}}}
        entry["status"] = "approximated" if entry["status"] == "translated" else entry["status"]
        entry["notes"].append(f"{t} rendered as a time series chart")
        return {"kind": "TimeSeriesChart", "spec": {}}

    # ------------------------------------------------------------------- queries
    def _ctx(self):
        return dq.Ctx(mapping=self.mapping, mode="dashboard", window="$__interval", metric_types=self.metric_types)

    def _requests(self, d, entry, wtype):
        out = []
        reqs = d.get("requests") or []
        if isinstance(reqs, dict):  # hostmap/scatter style
            reqs = list(reqs.values())
        for r in reqs:
            if "q" in r and r["q"]:
                for s in dq.legacy_series(r["q"]):
                    out.append(self._one(dq.parse(s), {}, entry, s, wtype))
            elif r.get("queries"):
                refs, log_qs, unsupported = {}, {}, set()
                for q in r["queries"]:
                    ds = q.get("data_source", "metrics")
                    if ds == "metrics":
                        refs[q["name"]] = dq.parse(q["query"])
                    elif ds == "logs":
                        log_qs[q["name"]] = q
                    else:
                        unsupported.add(q["name"])
                        entry["status"] = "manual"
                        note = f"`{ds}` data source not supported"
                        if note not in entry["notes"]:
                            entry["notes"].append(note)
                for f in r.get("formulas") or [{"formula": n} for n in refs]:
                    formula = f["formula"]
                    if any(re.search(rf"\b{re.escape(n)}\b", formula) for n in unsupported):
                        continue  # already reported above; translating it would only add a misleading parse error
                    if formula in log_qs:
                        out.append(self._log_count(log_qs[formula], entry))
                        continue
                    out.append(self._one(dq.parse(formula), refs, entry, _expand(formula, r["queries"]), wtype,
                                         alias=f.get("alias")))
            elif r.get("log_query") or r.get("apm_query") or r.get("rum_query"):
                entry["status"] = "manual"
                entry["notes"].append("legacy event-platform request format not supported")
        if wtype in ("heatmap", "distribution"):
            out = self._percentile_lines(out, entry)
        return [x for x in out if x]

    def _one(self, ast, refs, entry, original, wtype, alias=None):
        ctx = self._ctx()
        ctx.refs = refs
        pq = dq.translate(ast, ctx)
        entry["notes"].extend(n for n in ctx.notes if n not in entry["notes"])
        if ctx.status == "manual" or (ctx.status == "approximated" and entry["status"] == "translated"):
            entry["status"] = ctx.status
        entry["queries"].append({"datadog": original, "promql": pq.expr})
        spec = {"query": pq.expr}
        fmt = alias or dq.series_name_format(pq.groups)
        if fmt:
            spec["seriesNameFormat"] = fmt
        return {"kind": "TimeSeriesQuery", "spec": {"plugin": {"kind": "PrometheusTimeSeriesQuery", "spec": spec}}}

    def _log_count(self, q, entry):
        notes = []
        agg = (q.get("compute") or {}).get("aggregation", "count")
        if agg != "count":
            # A count chart would look valid but answer a different question; leave a placeholder instead.
            entry["status"] = "manual"
            entry["notes"].append(f"log `{agg}` over a measure has no Dash0 query equivalent; "
                                  "create a log-derived metric (signal to metrics) and chart that")
            return None
        groups = [to_label(self.mapping.log_field(g["facet"])) for g in q.get("group_by") or []]
        sel = logs_selector((q.get("search") or {}).get("query", ""), self.mapping, notes)
        by = f" by ({', '.join(groups)})" if groups else ""
        expr = f"sum{by} (increase({sel}[$__interval]))"
        entry["notes"].extend(notes)
        entry["queries"].append({"datadog": f"logs: {(q.get('search') or {}).get('query', '')}", "promql": expr})
        spec = {"query": expr}
        if groups:
            spec["seriesNameFormat"] = dq.series_name_format(groups)
        return {"kind": "TimeSeriesQuery", "spec": {"plugin": {"kind": "PrometheusTimeSeriesQuery", "spec": spec}}}

    def _percentile_lines(self, out, entry):
        lines = []
        for q in out:
            e = q["spec"]["plugin"]["spec"]["query"]
            m = re.match(r"^histogram_avg\((.*)\)$", e, re.S)
            if not m:
                lines.append(q)
                continue
            for p in ("0.5", "0.95", "0.99"):
                lines.append({"kind": "TimeSeriesQuery", "spec": {"plugin": {"kind": "PrometheusTimeSeriesQuery", "spec": {
                    "query": f"histogram_quantile({p}, {m.group(1)})", "seriesNameFormat": f"p{int(float(p) * 100)}"}}}})
        return lines

    def _log_stream(self, d, entry):
        notes = []
        filters = logtable_filters(d.get("query", ""), self.mapping, notes)
        cols = [{"key": "otel.log.time", "label": "Time", "colSize": "min-content"},
                {"key": "otel.log.severity.range", "label": "Level", "colSize": "min-content"},
                {"key": "service.name", "label": "Service", "colSize": "min-content"},
                {"key": "otel.log.body", "label": "Message"}]
        for c in d.get("columns") or []:
            if c in ("service", "host", "status"):
                if c == "host":
                    cols.insert(3, {"key": "host.name", "label": "Host", "colSize": "min-content"})
                continue
            key = self.mapping.log_field(c)
            cols.append({"key": key, "label": c.lstrip("@"), "colSize": "min-content"})
        entry["notes"].extend(notes)
        entry["queries"].append({"datadog": f"logs: {d.get('query', '')}", "promql": f"LogTable filters: {filters}"})
        return {"kind": "Panel", "spec": {"display": {"name": d.get("title") or "Logs"}, "plugin": {
            "kind": "LogTable", "spec": {"activeColumns": cols, "filters": filters, "showAttributePreview": True,
                                         "sort": {"sortField": "otel.log.time", "sortDirection": "desc"}}}}}

    # -------------------------------------------------------------------- layout
    def _place(self, pid, w, auto, free):
        lay = w.get("layout")
        ref = {"$ref": f"#/spec/panels/{pid}"}
        if lay and free:
            return {"content": ref, "x": int(lay["x"]) * 2, "y": int(lay["y"]) * 2,
                    "width": max(2, int(lay["width"]) * 2), "height": max(3, int(lay["height"]) * 2)}
        t = w.get("definition", {}).get("type")
        width, height = (8, 5) if t in ("query_value", "note", "free_text") else (12, 8)
        if t == "log_stream":
            width, height = 24, 10
        if lay:
            width, height = max(2, int(lay["width"]) * 2), max(3, int(lay["height"]) * 2)
        x, y = auto.next(width, height)
        return {"content": ref, "x": x, "y": y, "width": width, "height": height}


class _AutoLayout:
    def __init__(self):
        self.x = self.y = self.row_h = 0

    def next(self, w, h):
        if self.x + w > P_COLS:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        pos = (self.x, self.y)
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos


def _grid(items, title):
    spec = {"items": items}
    if title:
        spec["display"] = {"title": title, "collapse": {"open": True}}
    return {"kind": "Grid", "spec": spec}


def _markdown(title, text):
    return {"kind": "Panel", "spec": {"display": {"name": title}, "plugin": {"kind": "Markdown", "spec": {"text": text}}}}


def _desc(dd):
    d = (dd.get("description") or "").strip()
    src = f"Migrated from Datadog dashboard {dd.get('id', '')}."
    return f"{d} {src}".strip()


def _expand(formula, queries):
    names = {q["name"]: q.get("query") or (q.get("search") or {}).get("query", "") for q in queries}
    return formula + "  where " + "; ".join(f"{k} = {v}" for k, v in names.items() if k in formula) if names else formula

