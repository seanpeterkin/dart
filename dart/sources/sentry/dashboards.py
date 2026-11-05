"""Sentry dashboards -> Dash0 (Perses) dashboards; every widget gets a report row, none is dropped.

Input is Sentry's dashboard details JSON (DashboardDetailsModelSerializer). Widget queries go through
query.translate, the same translator detectors use, with the dashboard's project, environment, release
and global filters added to every query. Layout: Sentry's grid has 6 columns of 120 px rows (16 px gaps),
Perses 24 columns of 30 px rows (10 px gaps), so x/width scale by 4 and y/height by 3.
"""
import re

from ...core import assets
from ...core.eventquery import build, series_name_format
from ...core.logs import logtable_filters
from ...core.model import Asset
from .fields import APPROXIMATED, MANUAL, TRANSLATED, environment_filter
from .options import project_filter, resolve_project
from .query import signal_for, translate, worse

SENTRY_COLS = 6                          # sentry MAX_WIDGET_COLS / NUM_DESKTOP_COLS
X_SCALE = assets.P_COLS // SENTRY_COLS   # 4
Y_SCALE = 3                              # Sentry row 120+16 px, Perses row 30+10 px
DEFAULT_W = 2                            # sentry layoutUtils DEFAULT_WIDGET_WIDTH
SHORT = ("big_number", "details", "text")   # Sentry's default height is 1 row for these, else 2
ALL_PROJECTS = -1                        # sentry ALL_ACCESS_PROJECTS
TOP_N = 5                                # sentry TOP_N: grouped charts show this many groups unless `limit`
CHARTS = ("line", "area", "bar", "top_n")
WINDOW = {"line": "$__interval", "area": "$__interval", "bar": "$__interval", "top_n": "$__interval",
          "big_number": "$__range", "table": "$__range"}
_PERIOD = re.compile(r"^\d+[smhdw]$")
_DASHBOARD_FILTERS = ("release", "globalFilter")


class _Scope:
    """What the dashboard's own filters add to every widget: (filter, note) pairs, condition strings
    (release; global filters per widget type), notes, and a refusal that makes every query widget manual."""

    def __init__(self, d, ctx):
        self.extra, self.notes, self.status, self.refused = [], [], TRANSLATED, None
        self.release, self.global_filters = None, []
        try:
            self._projects(d.get("projects"), ctx)
            self._environment(d.get("environment"))
            self._filters(d.get("filters"))
        except ValueError as e:
            self.refused = str(e)

    def _projects(self, ids, ctx):
        if not isinstance(ids, list) or not all(isinstance(i, int) and not isinstance(i, bool) for i in ids):
            raise ValueError("dashboard projects filter missing from export" if ids is None else
                             f"dashboard projects filter {ids!r} is not a list of project ids")
        if ALL_PROJECTS in ids:
            return
        if not ids:
            self.status = APPROXIMATED
            self.notes.append('Sentry "My Projects" filter depends on the viewer; no service filter applied')
            return
        slugs = []
        for i in ids:
            slug, err = resolve_project(i, ctx.projects)
            if err:
                raise ValueError(err)
            slugs.append(slug)
        self.extra.append(project_filter(slugs, ctx.opts))

    def _environment(self, envs):
        if envs is None or envs == []:
            return
        if not isinstance(envs, list) or not all(isinstance(e, str) and e and "*" not in e for e in envs):
            raise ValueError(f"dashboard environment filter {envs!r} is not a list of environment names")
        self.extra.append(environment_filter(envs))

    def _filters(self, filters):
        if filters is None:
            return
        if not isinstance(filters, dict):
            raise ValueError(f"dashboard filters {filters!r} are not an object")
        unknown = sorted(k for k, v in filters.items() if v and k not in _DASHBOARD_FILTERS)
        if unknown:
            raise ValueError(f"dashboard filter `{', '.join(unknown)}` not supported")
        release = filters.get("release")
        if release:
            if not isinstance(release, list) or not all(isinstance(r, str) and r for r in release):
                raise ValueError(f"dashboard release filter {release!r} is not a list of releases")
            self.release = "release:[" + ", ".join('"' + r.replace('"', '\\"') + '"' for r in release) + "]"
        for g in filters.get("globalFilter") or []:
            if not isinstance(g, dict) or not isinstance(g.get("dataset"), str) \
                    or not isinstance(g.get("value"), str) or not g["value"].strip():
                raise ValueError(f"dashboard global filter {g!r} needs a `dataset` and a `value`")
            self.global_filters.append((g["dataset"], g["value"]))

    def conditions(self, conditions, widget_type):
        """The widget query's conditions ANDed with the dashboard's; None (missing) stays None."""
        if not isinstance(conditions, str):
            return None
        parts = [p for p in (conditions, self.release, *(v for ds, v in self.global_filters if ds == widget_type))
                 if p and p.strip()]
        return parts[0] if len(parts) == 1 else " ".join(f"({p})" for p in parts)


def _manual(entry, note, title):
    """Mark the row manual and return the placeholder panel that lists why (`note` None: already noted)."""
    entry["status"] = MANUAL
    if note is not None and note not in entry["notes"]:
        entry["notes"].append(note)
    return assets.markdown_panel(title, "**Sentry widget not migrated.**\n\n" +
                                 "\n".join(f"- {n}" for n in entry["notes"]))


def _approximate(entry, note):
    entry["status"] = worse(entry["status"], APPROXIMATED)
    if note not in entry["notes"]:
        entry["notes"].append(note)


def _source(aggregate, conditions, columns):
    out = aggregate if conditions is None or not conditions.strip() else f"{aggregate} | {conditions}"
    return out + (f" by {', '.join(columns)}" if columns else "")


def _strings(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _queries(w, scope):
    """Visible queries of a widget as (query, conditions, columns); None when the shape is unusable."""
    qs = w.get("queries")
    if not isinstance(qs, list) or not all(isinstance(q, dict) and _strings(q.get("aggregates") or [])
                                           and _strings(q.get("columns") or []) for q in qs):
        return None
    return [(q, scope.conditions(q.get("conditions"), w.get("widgetType")), q.get("columns") or [])
            for q in qs if q.get("isHidden") is not True]


def _translate(entry, agg, cond, cols, scope, ctx, wt):
    t = translate(None, None, agg, cond, cols, ctx.opts, scope.extra, widget_type=wt, projects=ctx.projects)
    for n in t.notes:
        if n not in entry["notes"]:
            entry["notes"].append(n)
    return t


def _log_table(w, entry, title, qs, scope, ctx):
    if len(qs) != 1:
        return _manual(entry, "a log list with several queries has no Dash0 equivalent", title)
    q, cond, _ = qs[0]
    t = _translate(entry, "count()", cond, None, scope, ctx, "logs")
    if t.status == MANUAL:
        return _manual(entry, "log filter not translatable", title)
    terms = []
    for f in t.query.filters:
        if f.op not in ("is", "is_not") or any("?" in v for v in f.values):
            return _manual(entry, f"`{f.key}` {f.op} {list(f.values)} is not expressible as a log table filter",
                           title)
        terms.append((f.key, f.op, list(f.values)))
    notes = []
    filters = logtable_filters(terms, notes)
    entry["status"] = worse(entry["status"], t.status)
    for n in notes:
        _approximate(entry, n)
    shown = [c for c in q.get("fields") or [] if c not in ("timestamp", "message", "severity", "project")]
    if shown:
        _approximate(entry, f"Sentry columns {', '.join(shown)} not carried over; Dash0 shows time, level, "
                            "service and body")
    entry["queries"].append({"source": f"logs: {cond or ''}", "promql": f"LogTable filters: {filters}"})
    cols = [{"key": "otel.log.time", "label": "Time", "colSize": "min-content"},
            {"key": "otel.log.severity.range", "label": "Level", "colSize": "min-content"},
            {"key": "service.name", "label": "Service", "colSize": "min-content"},
            {"key": "otel.log.body", "label": "Message"}]
    return assets.panel(title, {"kind": "LogTable", "spec": {
        "activeColumns": cols, "filters": filters, "showAttributePreview": True,
        "sort": {"sortField": "otel.log.time", "sortDirection": "desc"}}})


def _plugin(dt, units, entry):
    seconds = units == {"seconds"}   # F2: the unit the builder reports, never the aggregate's name
    if "seconds" in units and not seconds and dt != "table":
        _approximate(entry, "durations (seconds) and other values share one axis; no unit set")
    if dt == "big_number":
        return {"kind": "StatChart", "spec": {"calculation": "last-number", "format": (
            {"unit": "seconds"} if seconds else {"unit": "decimal", "shortValues": True})}}
    if dt == "table":
        return {"kind": "TimeSeriesTable", "spec": {}}
    spec = {"legend": {"mode": "list", "position": "bottom"}}
    if seconds:
        spec["yAxis"] = {"format": {"unit": "seconds"}}
    if dt == "bar":
        spec["visual"] = {"display": "bar"}
    return {"kind": "TimeSeriesChart", "spec": spec}


def _widget(w, scope, ctx, entry, title):
    """The Perses panel for one widget; `entry` (its report row) is filled in along the way."""
    dt, wt = w.get("displayType"), w.get("widgetType")
    if dt == "text":
        desc = w.get("description")
        return assets.markdown_panel(title, desc if isinstance(desc, str) else "")
    if dt not in WINDOW:
        what = "displayType missing from export" if dt is None else f"Sentry display type `{dt}` has no Dash0 panel"
        return _manual(entry, what, title)
    qs = _queries(w, scope)
    if not qs:
        return _manual(entry, "widget queries malformed in the export" if qs is None else
                       "widget has no queries in the export", title)
    if signal_for(None, None, wt) is None:
        return _manual(entry, f"Sentry widget type `{wt}` has no Dash0 equivalent", title)
    if scope.refused:
        return _manual(entry, scope.refused, title)
    entry["status"] = worse(entry["status"], scope.status)
    entry["notes"].extend(n for n in scope.notes if n not in entry["notes"])
    aggregates = [q.get("aggregates") or [] for q, _, _ in qs]
    if dt == "table" and not any(aggregates):
        if wt == "logs":
            return _log_table(w, entry, title, qs, scope, ctx)
        return _manual(entry, f"a list of individual {wt} events has no Dash0 panel", title)
    limit = w.get("limit") if isinstance(w.get("limit"), int) and w.get("limit") > 0 else TOP_N
    perses, units, failed = [], set(), False
    for (q, cond, cols), aggs in zip(qs, aggregates, strict=True):
        sel = q.get("selectedAggregate")
        if dt == "big_number" and isinstance(sel, int) and 0 <= sel < len(aggs):
            aggs = [aggs[sel]]
        elif dt == "big_number" and len(aggs) > 1:
            _approximate(entry, f"Sentry big number shows one of its {len(aggs)} aggregates; Dash0 shows all")
        if not aggs:
            failed = True
            entry["notes"].append(f"query `{q.get('name') or ''}` has no aggregates")
        for agg in aggs:
            t = _translate(entry, agg, cond, cols, scope, ctx, wt)
            if t.status == MANUAL:
                failed = True
                continue
            try:
                b = build(t.query, WINDOW[dt])
            except ValueError as e:
                failed = True
                entry["notes"].append(f"`{agg}` not expressible in PromQL: {e}")
                continue
            entry["status"] = worse(entry["status"], t.status)
            expr = f"topk({limit}, {b.expr})" if dt == "top_n" else b.expr
            units.add(b.unit)
            entry["queries"].append({"source": _source(agg, cond, cols), "promql": expr})
            perses.append(assets.promql_query(expr, q.get("name") or series_name_format(b.groups)))
    if not perses:
        return _manual(entry, None, title)
    if failed:   # the panel shows what translated; the rest needs a human
        entry["status"] = MANUAL
    if dt == "area":
        _approximate(entry, "Sentry area chart shown as lines")
    if dt == "top_n":
        _approximate(entry, "top-N per step, not over the range")
    elif dt in CHARTS and any(cols for _, _, cols in qs):
        _approximate(entry, f"Sentry charts only the top {limit} groups (ranked over the whole range, the rest as "
                            "Other); Dash0 shows every group")
    if dt == "table":
        _approximate(entry, "Sentry table shown as one row per series with its value over the range (Sentry's "
                            "sort and row limit not carried over)")
    return assets.panel(title, _plugin(dt, units, entry), perses)


def _layout(w):
    """(x, y, w, h) on Sentry's grid, or None when absent or invalid."""
    lay = w.get("layout")
    if not isinstance(lay, dict):
        return None
    v = [lay.get(k) for k in ("x", "y", "w", "h")]
    if not all(isinstance(n, int) and not isinstance(n, bool) for n in v):
        return None
    x, y, wd, h = v
    return (x, y, wd, h) if x >= 0 and y >= 0 and wd >= 1 and h >= 1 and x + wd <= SENTRY_COLS else None


def _pid(title, panels):
    base = assets.slug(title, 40)
    pid, n = base, 2
    while pid in panels:
        pid, n = f"{base}-{n}", n + 1
    return pid


def convert_dashboard(d, ctx) -> Asset:
    """One Sentry dashboard -> an Asset holding the Perses dashboard and one report row per widget."""
    did = str(d.get("id", ""))
    title = d.get("title") if isinstance(d.get("title"), str) and d.get("title").strip() else f"Sentry dashboard {did}"
    scope = _Scope(d, ctx)
    widgets, prebuilt = d.get("widgets"), d.get("prebuiltId")
    rows, panels, placed, unplaced = [], {}, [], []
    gap = (f"Sentry prebuilt dashboard (prebuiltId {prebuilt}): its widgets are defined in Sentry's UI code and "
           "not exported" if prebuilt is not None else None if isinstance(widgets, list) else
           "widgets missing from export")
    # a dashboard whose widgets cannot be read gets one manual row saying so, never an empty "success"
    todo = [({"title": title}, gap)] if gap else []
    todo += [(w if isinstance(w, dict) else {}, None) for w in (widgets if isinstance(widgets, list) else [])]
    for w, missing in todo:
        wtitle = w.get("title") if isinstance(w.get("title"), str) and w.get("title") else \
            f"{w.get('displayType') or 'Sentry'} widget"
        dt, wt = w.get("displayType"), w.get("widgetType")
        entry = {"widget": wtitle, "type": "dashboard" if missing else f"{wt}/{dt}" if wt else str(dt),
                 "status": TRANSLATED, "notes": [], "queries": []}
        panel = _manual(entry, missing, wtitle) if missing else _widget(w, scope, ctx, entry, wtitle)
        pid = _pid(wtitle, panels)
        panels[pid] = panel
        entry["panel_id"] = pid
        rows.append(entry)
        ref = {"$ref": f"#/spec/panels/{pid}"}
        lay = _layout(w)
        if lay:
            x, y, wd, h = lay
            placed.append({"content": ref, "x": x * X_SCALE, "y": y * Y_SCALE, "width": wd * X_SCALE,
                           "height": h * Y_SCALE})
        else:
            if w.get("layout") is not None:
                entry["notes"].append(f"Sentry layout {w.get('layout')!r} is not valid; panel placed automatically")
            unplaced.append((ref, DEFAULT_W * X_SCALE, (1 if dt in SHORT else 2) * Y_SCALE))
    top = max((i["y"] + i["height"] for i in placed), default=0)
    auto = assets.AutoLayout()
    for ref, wd, h in unplaced:   # Sentry also places widgets without a layout below the others
        x, y = auto.next(wd, h)
        placed.append({"content": ref, "x": x, "y": top + y, "width": wd, "height": h})
    period = d.get("period")
    doc = assets.dashboard(ctx.source, title, did, [assets.grid(placed)] if placed else [], panels,
                           duration=period if isinstance(period, str) and _PERIOD.match(period) else "1h")
    return Asset(name=title, source_id=did, doc=doc, report={"name": title, "id": did, "widgets": rows})
