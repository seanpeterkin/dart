"""Datadog dashboard JSON -> Dash0 Perses dashboard YAML."""
import json
import re

from ...core import assets
from ...core.eventquery import SPAN_DURATION_METRIC, build
from ...core.logs import logtable_columns, logtable_plugin, logtable_query
from ...core.promql import anchored, quote, wildcard_regex
from . import ddquery as dq
from . import spans
from .logs import Untranslatable as LogsUntranslatable, group_label, logs_selectors, logtable_filters

DD_COLS = 12   # Datadog grid width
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
    "topology_map": "Use the Dash0 service map",
}


SCALAR_WIDGETS = ("query_value", "toplist", "query_table", "sunburst")


def _top_limit(q, wtype):
    """A top list's group limit (Datadog shows only the top N groups)."""
    if wtype != "toplist":
        return None
    limits = [g.get("limit") for g in _group_by(q) if isinstance(g.get("limit"), int)]
    return limits[0] if limits else None


# widget types whose panel shows query results: one without a query would be an empty panel marked translated
QUERY_WIDGETS = {"timeseries", "query_value", "toplist", "query_table", "heatmap", "distribution", "change",
                 "sunburst", "treemap", "geomap", "scatterplot"}


def _group_by(q):
    """A query's group_by as [{"facet": ...}]: Datadog sends a list of facets, or (logs) an object
    `{fields: [...], limit, sort}`."""
    gb = q.get("group_by")
    if isinstance(gb, dict):
        return [{"facet": f, "limit": gb.get("limit")} for f in gb.get("fields") or [] if isinstance(f, str)]
    return [g for g in gb or [] if isinstance(g, dict) and isinstance(g.get("facet"), str)]


def _group_children(d):
    """A group's widgets, with groups nested inside it flattened into it (their panels would be lost)."""
    for cw in d.get("widgets") or []:
        if not isinstance(cw, dict):
            continue
        cd = cw.get("definition") if isinstance(cw.get("definition"), dict) else {}
        if cd.get("type") == "group":
            yield from _group_children(cd)
        else:
            yield cw


_VAR_REF = re.compile(r"(?:@?[\w.\-]+:)?\$([A-Za-z_]\w*)(?:\.value)?\b")


def _with_prefix(tv):
    """A free-form variable (no `prefix`) holds a whole `key:value` tag. With such a default it is a variable
    on that key; without one Dash0 has no equivalent (see _without_undeclared_variables)."""
    if tv.get("prefix") or not isinstance(tv.get("default"), str) or ":" not in tv["default"]:
        return tv
    key, value = tv["default"].split(":", 1)
    return {**tv, "prefix": key.strip(), "default": value.strip()}


def _without_undeclared_variables(w, declared, free_form=()):
    """A widget whose queries reference `$nope`, a variable the dashboard does not define, with that filter
    removed and a note. Left in, it would be invalid PromQL; Datadog itself has no value for it. A free-form
    variable without a `key:value` default has no Dash0 equivalent and is removed the same way."""
    d = w.get("definition") if isinstance(w.get("definition"), dict) else {}
    if not d or "requests" not in d and d.get("type") != "group":
        return w
    missing = set()

    def drop(m):
        if m.group(1) in declared or m.group(1).startswith("__"):
            return m.group(0)
        missing.add(m.group(1))
        return "*"
    if d.get("type") == "group":
        return {**w, "definition": {**d, "widgets": [_without_undeclared_variables(cw, declared) if isinstance(cw, dict)
                                                     else cw for cw in d.get("widgets") or []]}}
    requests = json.loads(_VAR_REF.sub(drop, json.dumps(d["requests"])))
    if not missing:
        return w
    notes = []
    undefined = ", ".join(f"`${n}`" for n in sorted(missing - set(free_form)))
    if undefined:
        notes.append(f"{undefined} is not a variable of this dashboard; its filter was removed, so the panel is "
                     "unfiltered there")
    free = ", ".join(f"`${n}`" for n in sorted(missing & set(free_form)))
    if free:
        notes.append(f"{free} is a free-form variable (a whole `key:value` tag, no default to take the key from); "
                     "Dash0 filter variables filter one attribute, so its filter was removed")
    return {**w, "definition": {**d, "requests": requests}, "_dart_notes": list(w.get("_dart_notes") or []) + notes}

_IDENT = re.compile(r"[A-Za-z_]\w*")


def _identifier_variables(dd, tvars):
    """Datadog variable names may hold `-` and `.` (`Device-ID`, `device.ip`), which every query parser here
    would split (`$Device-ID` read as `$Device` and a negated `ID`). Such variables get an identifier name
    (`Device_ID`; the dashboard still shows `Device-ID`) and every `$Device-ID` / `$Device-ID.value` in the
    dashboard is renamed to match, longest name first."""
    taken = {tv["name"] for tv in tvars if _IDENT.fullmatch(tv["name"])}
    renames = {}
    for tv in tvars:
        name = tv["name"]
        if name in taken or name in renames or not name:
            continue
        base = re.sub(r"[^A-Za-z0-9_]", "_", name)
        base = base if _IDENT.fullmatch(base) else f"v_{base}"
        new, i = base, 2
        while new in taken:
            new, i = f"{base}_{i}", i + 1
        taken.add(new)
        renames[name] = new
    if not renames:
        return dd, tvars
    ref = re.compile(r"\$(" + "|".join(re.escape(n) for n in sorted(renames, key=len, reverse=True)) +
                     r")(?=\.value\b|[^\w.\-]|$)")
    widgets = json.loads(ref.sub(lambda m: "$" + renames[m.group(1)], json.dumps(dd["widgets"])))
    tvars = [{**tv, "name": renames[tv["name"]], "display_name": tv["name"]} if tv["name"] in renames else tv
             for tv in tvars]
    return {**dd, "widgets": widgets, "template_variables": tvars}, tvars

class DashboardConverter:
    def __init__(self, mapping, metric_types, source, metric_units=None):
        self.mapping = mapping
        self.metric_types = metric_types
        self.metric_units = metric_units or {}
        self.source = source

    # ------------------------------------------------------------------ public
    def convert(self, dd):
        """-> (dashboard doc, widget report entries). A dashboard the converter cannot handle as a whole
        becomes an empty dashboard whose one entry says so; it never stops the run."""
        try:
            return self._convert(dd)
        except Exception as e:  # noqa: BLE001  (a converter bug must not abort the whole migration)
            title = dd.get("title") if isinstance(dd.get("title"), str) else "Untitled"
            self.variable_matchers = {}
            note = (f"DART could not convert this dashboard ({type(e).__name__}: {e}); left for review. Please "
                    "report it with the original dashboard")
            panels = {"not-migrated": assets.markdown_panel("Not migrated", f"**{note}**")}
            doc = assets.dashboard(self.source, title, str(dd.get("id", "")),
                                   [assets.grid([{"content": {"$ref": "#/spec/panels/not-migrated"}, "x": 0, "y": 0,
                                                  "width": 24, "height": 6}], None)], panels)
            return doc, [{"widget": "(whole dashboard)", "type": "dashboard", "group": None, "status": "manual",
                          "notes": [note], "queries": []}]

    def _convert(self, dd):
        self.panels, self.report, self.layouts, self.variable_matchers = {}, [], [], {}
        tvars = [_with_prefix(tv) for tv in dd.get("template_variables") or []
                 if isinstance(tv, dict) and isinstance(tv.get("name"), str)]
        free_form = {tv["name"] for tv in tvars if not tv.get("prefix")}
        tvars = [tv for tv in tvars if tv.get("prefix")]
        widgets = dd.get("widgets") if isinstance(dd.get("widgets"), list) else []
        for i, w in enumerate(widgets):
            if not isinstance(w, dict):
                self.report.append({"widget": f"widget {i + 1}", "type": "unknown", "group": None, "status": "manual",
                                    "notes": [f"not a widget object ({type(w).__name__}); skipped"], "queries": []})
        dd = {**dd, "template_variables": tvars, "widgets": [w for w in widgets if isinstance(w, dict)]}
        dd, tvars = _identifier_variables(dd, tvars)
        self.template_vars = {tv["name"]: tv for tv in tvars}
        dd = {**dd, "widgets": [_without_undeclared_variables(w, self.template_vars, free_form) for w in dd["widgets"]]}
        free = dd.get("layout_type") == "free"
        top_items = []
        auto = assets.AutoLayout()
        for w in dd.get("widgets", []):
            d = w.get("definition") if isinstance(w.get("definition"), dict) else {}
            w = {**w, "definition": d}
            if d.get("type") == "group":
                items, gauto = [], assets.AutoLayout()
                for cw in _group_children(d):
                    pid = self._panel(cw, d.get("title"))
                    if pid:
                        items.append(self._place(pid, cw, gauto, False))
                self.layouts.append(assets.grid(items, d.get("title") or "Group"))
                continue
            pid = self._panel(w, None)
            if pid:
                top_items.append(self._place(pid, w, auto, free))
        if top_items:
            self.layouts.insert(0, assets.grid(top_items, None))

        title = dd.get("title", "Untitled")
        doc = assets.dashboard(self.source, title, dd.get("id", ""), self.layouts, self.panels,
                               description=dd.get("description") or "",
                               variables=[self._variable(tv) for tv in dd.get("template_variables") or []])
        return doc, self.report

    # ----------------------------------------------------------------- variables
    def _variable(self, tv):
        tag = tv.get("prefix") or tv["name"]
        attr = self.mapping.attr(tag)
        label, val_map = self.mapping.tag(tag)
        defaults = [tv["default"]] if tv.get("default") else list(tv.get("defaults") or [])
        defaults = [val_map(v) for v in defaults if v and v != "*"]
        spec = {"name": tv["name"], "attributeKey": attr, "display": {"name": tv.get("display_name", tv["name"])}}
        # what --validate puts in place of `$name` (None: no default, so the query is checked unfiltered)
        self.variable_matchers[tv["name"]] = None
        if defaults:
            spec.update({"operator": "is" if len(defaults) == 1 else "is_one_of", "values": defaults})
            self.variable_matchers[tv["name"]] = (f"{label}={quote(defaults[0])}" if len(defaults) == 1 else
                                                  f"{label}=~{quote(anchored('|'.join(wildcard_regex(v) for v in defaults)))}")
        else:
            spec.update({"operator": "is_set", "values": []})
        return {"kind": "Dash0FilterVariable", "spec": spec}

    # -------------------------------------------------------------------- panels
    def _panel(self, w, group):
        d = w.get("definition") if isinstance(w.get("definition"), dict) else {}
        t = d.get("type") if isinstance(d.get("type"), str) else None
        title = d.get("title") if isinstance(d.get("title"), str) and d.get("title") else (
            t.replace("_", " ").title() if t else "Panel")
        pid = assets.panel_id(title, self.panels)
        entry = {"widget": title, "type": t or "unknown", "group": group, "status": "translated",
                 "notes": list(w.get("_dart_notes") or []), "queries": []}
        if entry["notes"]:
            entry["status"] = "approximated"
        self.report.append(entry)
        self._event_range = False
        if not t:
            entry["status"] = "manual"
            entry["notes"].append("the widget has no definition or type; left for review")
            self.panels[pid] = assets.markdown_panel(title, "**Not migrated automatically.** The Datadog widget "
                                                            "has no definition or type.")
            entry["panel_id"] = pid
            return pid
        try:
            panel = self._build(t, d, entry)
            if t in QUERY_WIDGETS and not entry["queries"] and entry["status"] != "manual":
                entry["status"] = "manual"
                entry["notes"].append("the widget has no queries; left for review")
        except dq.TranslationError as e:
            entry["status"] = "manual"
            entry["notes"].append(f"query not parseable: {e}")
            panel = assets.markdown_panel(title, f"**Not migrated automatically.** {e}\n\nOriginal Datadog definition type: `{t}`")
        except Exception as e:  # noqa: BLE001  (a converter bug must not abort the whole migration)
            entry["status"] = "manual"
            entry["queries"] = []
            entry["notes"].append(f"DART could not convert this ({type(e).__name__}: {e}); left for review. Please report it with the original query")
            panel = assets.markdown_panel(title, f"**Not migrated automatically.**\n\nOriginal Datadog definition type: `{t}`")
        if panel is None:
            return None
        self.panels[pid] = panel
        entry["panel_id"] = pid
        return pid

    def _build(self, t, d, entry):
        title = d.get("title") or ""
        if t in ("note", "free_text"):
            text = d.get("content") or d.get("text") or ""
            return assets.markdown_panel(title or "Note", text)
        if t in UNSUPPORTED_WIDGETS:
            entry["status"] = "manual"
            entry["notes"].append(UNSUPPORTED_WIDGETS[t])
            return assets.markdown_panel(title or t, f"**Datadog `{t}` widget not migrated.**\n\n{UNSUPPORTED_WIDGETS[t]}.")
        if t == "log_stream":
            return self._log_stream(d, entry)
        if t == "list_stream":
            return self._list_stream(d, entry)
        if t in ("timeseries", "query_value", "toplist", "query_table", "sunburst", "change", "heatmap",
                 "distribution", "scatterplot", "geomap", "treemap"):
            queries = self._requests(d, entry, t)
            if not queries and entry["status"] == "manual":
                return assets.markdown_panel(title or t, "**Not migrated automatically.**\n\n" + "\n".join(f"- {n}" for n in entry["notes"]))
            plugin = self._plugin(t, d, entry)
            if t in ("query_value", "sunburst") and self._event_range:
                plugin["spec"]["calculation"] = "last-number"   # the query already covers the whole range
            if t == "query_value" and plugin["spec"]["calculation"] == "sum" and any(
                    "/" in q["source"].split("where")[0] for q in entry["queries"]):
                # a ratio of sums is not the sum of per-interval ratios
                plugin["spec"]["calculation"] = "mean"
                entry["notes"].append("ratio over the whole window shown as the mean of per-interval ratios")
                if entry["status"] == "translated":
                    entry["status"] = "approximated"
            return {"kind": "Panel", "spec": {"display": {"name": title}, "plugin": plugin, "queries": queries}}
        entry["status"] = "manual"
        entry["notes"].append(f"widget type `{t}` is not supported by the converter")
        return assets.markdown_panel(title or t, f"**Datadog `{t}` widget not migrated.**")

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
            return assets.table_plugin()
        if t == "sunburst":
            agg = (d.get("requests") or [{}])[0]
            agg = agg.get("aggregator") or (agg.get("queries") or [{}])[0].get("aggregator") or "sum"
            calc = {"avg": "mean", "sum": "sum", "last": "last-number", "max": "max", "min": "min"}.get(agg, "sum")
            return {"kind": "PieChart", "spec": {"calculation": calc, "format": {"unit": "decimal", "shortValues": True}}}
        if t in ("heatmap", "distribution"):
            entry["status"] = "approximated" if entry["status"] == "translated" else entry["status"]
            entry["notes"].append(f"{t} rendered as a time series of the query (Dash0HeatmapChart needs a histogram "
                                  "query)")
            return {"kind": "TimeSeriesChart", "spec": {"legend": {"mode": "list", "position": "bottom"}}}
        entry["status"] = "approximated" if entry["status"] == "translated" else entry["status"]
        entry["notes"].append(f"{t} rendered as a time series chart")
        return {"kind": "TimeSeriesChart", "spec": {}}

    # ------------------------------------------------------------------- queries
    def _ctx(self):
        return dq.Ctx(mapping=self.mapping, mode="dashboard", window="$__interval", metric_types=self.metric_types,
                      metric_units=self.metric_units)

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
                    elif ds == "spans":
                        raw = self._span_query(q, entry, wtype)
                        if raw is None:
                            unsupported.add(q["name"])
                        else:
                            refs[q["name"]] = raw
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
                        out.append(self._log_count(log_qs[formula], entry, wtype))
                        continue
                    for n, lq in log_qs.items():   # a formula over log queries: each one is an operand
                        if n not in refs and re.search(rf"\b{re.escape(n)}\b", formula):
                            raw = self._log_raw(lq, entry, wtype)
                            if raw is None:
                                unsupported.add(n)
                            else:
                                refs[n] = raw
                    if any(re.search(rf"\b{re.escape(n)}\b", formula) for n in unsupported):
                        continue
                    out.append(self._one(dq.parse(formula), refs, entry, _expand(formula, r["queries"]), wtype,
                                         alias=f.get("alias")))
            elif r.get("apm_query") or r.get("log_query"):
                # the legacy event-platform request format: one query, same search and compute
                legacy = r.get("apm_query") or r.get("log_query")
                compute = legacy.get("compute") or {}
                q = {"name": "q", "search": legacy.get("search") or {}, "group_by": legacy.get("group_by") or [],
                     "compute": {"aggregation": compute.get("aggregation", "count"), "metric": compute.get("facet")}}
                if r.get("log_query"):
                    out.append(self._log_count(q, entry, wtype))
                else:
                    raw = self._span_query(q, entry, wtype)
                    if raw is not None:
                        out.append(self._one(dq.parse("q"), {"q": raw}, entry, f"spans: {q['search'].get('query', '')}", wtype))
            elif r.get("rum_query"):
                entry["status"] = "manual"
                entry["notes"].append("RUM requests are not supported")
        if wtype in ("heatmap", "distribution"):
            out = self._percentile_lines(out, entry)
        return [x for x in out if x]

    def _one(self, ast, refs, entry, original, wtype, alias=None):
        ctx = self._ctx()
        ctx.refs = refs
        pq = dq.translate(ast, ctx)
        for name, tv in self.template_vars.items():
            tag = tv.get("prefix") or name
            for metric in set(re.findall(r"([A-Za-z_][\w.]*)\{[^}]*\$" + re.escape(name) + r"\b", original)):
                if self.mapping.attr(tag, metric=metric) != self.mapping.attr(tag):
                    ctx.approx(f"variable `${name}` filters `{self.mapping.attr(tag)}`, but `{metric}` reads `{tag}` "
                               f"from `{self.mapping.attr(tag, metric=metric)}` (metric_tags); it does not filter "
                               "that metric as intended")
        entry["notes"].extend(n for n in ctx.notes if n not in entry["notes"])
        if ctx.status == "manual" or (ctx.status == "approximated" and entry["status"] == "translated"):
            entry["status"] = ctx.status
        entry["queries"].append({"source": original, "promql": pq.expr})
        spec = {"query": pq.expr}
        fmt = alias or dq.series_name_format(pq.groups)
        if fmt:
            spec["seriesNameFormat"] = fmt
        return {"kind": "TimeSeriesQuery", "spec": {"plugin": {"kind": "PrometheusTimeSeriesQuery", "spec": spec}}}

    def _event_window(self, wtype):
        """Datadog aggregates span and log queries in single-value, top-list and table widgets over the
        whole time frame: `$__range`, read as the last value. Charts keep per-interval values."""
        if wtype in SCALAR_WIDGETS:
            self._event_range = True
            return "$__range"
        return "$__interval"

    def _span_query(self, q, entry, wtype=None):
        """A `spans` data-source query -> dq.Raw (formulas can use it like a metric query); None, with
        the entry marked for review, when it has no Dash0 equivalent. Durations stay in nanoseconds, as
        Datadog's @duration is, so formulas over them (`q / 1000000`) keep their meaning."""
        search = (q.get("search") or {}).get("query", "")
        compute = q.get("compute") or {}
        window = self._event_window(wtype)
        try:
            eq, notes = spans.event_query(compute.get("aggregation"), compute.get("metric"),
                                          spans.parse_span_search(search, self.mapping),
                                          spans.group_keys([g["facet"] for g in _group_by(q)], self.mapping))
            built = build(eq, window, latency_metric=SPAN_DURATION_METRIC)
        except (dq.Untranslatable, ValueError) as e:
            entry["status"] = "manual"
            if str(e) not in entry["notes"]:
                entry["notes"].append(str(e))
            return None
        entry["notes"].extend(n for n in notes if n not in entry["notes"])
        if entry["status"] == "translated":
            entry["status"] = "approximated"
        variables = spans.template_variables(search)
        limit = _top_limit(q, wtype)

        def finish(expr):
            expr = spans.with_variables(expr, variables)
            if eq.fn in ("avg", "sum", "quantile"):
                expr = f"1e9 * {expr}"
            return f"topk({limit}, {expr})" if limit else expr
        if eq.fn in ("avg", "sum", "quantile"):
            note = "span duration in nanoseconds, as Datadog shows @duration"
            if note not in entry["notes"]:
                entry["notes"].append(note)
        return dq.Raw(finish(built.expr), list(built.groups),
                      shifted=lambda off: finish(build(eq, window, offset=off, latency_metric=SPAN_DURATION_METRIC).expr))

    def _log_expr(self, q, entry, wtype, offset=""):
        """A `logs` query -> (PromQL, groups), or None with the entry marked for review. `count` counts
        logs; `cardinality` counts the distinct values of a facet."""
        notes = []
        compute = q.get("compute") or {}
        agg = compute.get("aggregation", "count")
        facet = compute.get("metric")
        if agg not in ("count", "cardinality") or (agg == "cardinality" and not isinstance(facet, str)):
            # A count chart would look valid but answer a different question; leave a placeholder instead.
            entry["status"] = "manual"
            entry["notes"].append(f"log `{agg}` over a measure has no Dash0 query equivalent; "
                                  "create a log-derived metric (signal to metrics) and chart that")
            return None
        groups = [group_label(g["facet"], self.mapping) for g in _group_by(q)]
        try:
            sels = logs_selectors((q.get("search") or {}).get("query", ""), self.mapping, notes)
        except LogsUntranslatable as e:
            entry["status"] = "manual"
            entry["notes"].append(str(e))
            return None
        by = f" by ({', '.join(groups)})" if groups else ""
        window = self._event_window(wtype)
        shift = f" offset {offset}" if offset else ""
        if agg == "cardinality":   # distinct values: one series per value that had logs, counted
            attr = group_label(facet, self.mapping)
            inner = f"sum by ({', '.join(groups + [attr])}) ({dq._each(lambda s: f'increase({s}[{window}]{shift})', sels)})"
            expr = f"count{by} ({inner} > 0)"
        else:
            expr = f"sum{by} ({dq._each(lambda s: f'increase({s}[{window}]{shift})', sels)})"
        if notes and entry["status"] == "translated":
            entry["status"] = "approximated"
        entry["notes"].extend(n for n in notes if n not in entry["notes"])
        return expr, groups

    def _log_raw(self, q, entry, wtype):
        """A `logs` query as a formula operand (dq.Raw), like a span query; None when it has no equivalent."""
        built = self._log_expr(q, entry, wtype)
        if built is None:
            return None
        expr, groups = built
        return dq.Raw(expr, list(groups), shifted=lambda off: self._log_expr(q, entry, wtype, offset=off)[0])

    def _log_count(self, q, entry, wtype=None):
        built = self._log_expr(q, entry, wtype)
        if built is None:
            return None
        expr, groups = built
        limit = _top_limit(q, wtype)
        if limit:
            expr = f"topk({limit}, {expr})"
        entry["queries"].append({"source": f"logs: {(q.get('search') or {}).get('query', '')}", "promql": expr})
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

    def _list_stream(self, d, entry):
        """A list stream widget: a `logs_stream` request is a log table; other streams (issues, audit, RUM,
        traces) are Dash0 explorer views."""
        req = (d.get("requests") or [{}])[0] if isinstance(d.get("requests"), list) else {}
        query = req.get("query") if isinstance(req.get("query"), dict) else {}
        source = query.get("data_source")
        if source != "logs_stream":
            entry["status"] = "manual"
            note = f"`{source}` list streams are replaced by the Dash0 explorers"
            entry["notes"].append(note)
            return assets.markdown_panel(d.get("title") or "List stream", f"**Datadog list stream not migrated.**\n\n{note}.")
        columns = [c.get("field") for c in req.get("columns") or [] if isinstance(c, dict) and isinstance(c.get("field"), str)]
        columns = [c for c in columns if c not in ("status_line", "timestamp", "content", "message")]
        return self._log_stream({"title": d.get("title"), "query": query.get("query_string") or "", "columns": columns},
                                entry)

    def _log_stream(self, d, entry):
        notes = []
        title = d.get("title") or "Logs"
        try:
            filters = logtable_filters(d.get("query", ""), self.mapping, notes)
        except ValueError as e:   # a filter that would show different logs: placeholder, never a wrong table
            entry["status"] = "manual"
            entry["notes"].extend(notes + [str(e)])
            return assets.markdown_panel(title, "**Not migrated automatically.**\n\n"
                                         + "\n".join(f"- {n}" for n in entry["notes"]))
        cols = logtable_columns()
        for c in d.get("columns") or []:
            if c in ("service", "host", "status"):
                if c == "host":
                    cols.insert(3, {"key": "host.name", "label": "Host", "colSize": "min-content"})
                continue
            key = self.mapping.log_field(c)
            cols.append({"key": key, "label": c.lstrip("@"), "colSize": "min-content"})
        entry["notes"].extend(notes)
        entry["queries"].append({"source": f"logs: {d.get('query', '')}", "promql": logtable_query(filters)})
        return assets.panel(title, logtable_plugin(filters, cols))

    # -------------------------------------------------------------------- layout
    def _place(self, pid, w, auto, free):
        lay = w.get("layout")
        ref = {"$ref": f"#/spec/panels/{pid}"}
        try:
            lay = {k: int(float(lay[k])) for k in ("x", "y", "width", "height")} if isinstance(lay, dict) else None
        except (KeyError, TypeError, ValueError):
            lay = None   # an unreadable layout: placed automatically
        if lay and free:
            return {"content": ref, "x": lay["x"] * 2, "y": lay["y"] * 2,
                    "width": max(2, lay["width"] * 2), "height": max(3, lay["height"] * 2)}
        t = w.get("definition", {}).get("type")
        width, height = (8, 5) if t in ("query_value", "note", "free_text") else (12, 8)
        if t in ("log_stream", "list_stream"):
            width, height = 24, 10
        if lay:
            width, height = max(2, int(lay["width"]) * 2), max(3, int(lay["height"]) * 2)
        x, y = auto.next(width, height)
        return {"content": ref, "x": x, "y": y, "width": width, "height": height}


def _expand(formula, queries):
    names = {q["name"]: q.get("query") or (q.get("search") or {}).get("query", "") for q in queries}
    return formula + "  where " + "; ".join(f"{k} = {v}" for k, v in names.items() if k in formula) if names else formula

