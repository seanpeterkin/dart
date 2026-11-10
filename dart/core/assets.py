"""Builders for the Dash0 documents every source produces.

Dash0 rules that do not depend on the source live here, so each new source gets them for free:
folder paths must start with `/`, check rules over windows longer than 70 minutes need a 5 minute
evaluation interval, Dash0 shows a rule as "<group> - <alert>", and a rule that needs review is
created disabled with the reasons in its description.
"""
import re

P_COLS = 24  # Perses grid width


def slug(s, maxlen=60):
    s = re.sub(r"[^a-z0-9]+", "-", (s or "").lower()).strip("-")
    return (s[:maxlen].strip("-")) or "untitled"


def folder(source):
    return f"/Migrated from {source.display}"


# ------------------------------------------------------------------ dashboards
def dashboard(source, name, source_id, layouts, panels, description="", variables=None, duration="1h"):
    doc = {
        "apiVersion": "perses.dev/v1alpha1",
        "kind": "PersesDashboard",
        "metadata": {
            "name": slug(name),
            "annotations": {"dash0.com/folder-path": folder(source)},
            "labels": {"migrated-from": source.key, "source-id": str(source_id or "")},
        },
        "spec": {
            "display": {"name": name,
                        "description": f"{(description or '').strip()} "
                                       f"Migrated from {source.display} dashboard {source_id or ''}.".strip()},
            "duration": duration,
            "variables": list(variables or []),
            "layouts": layouts,
            "panels": panels,
        },
    }
    if not doc["spec"]["variables"]:
        del doc["spec"]["variables"]
    return doc


def panel(title, plugin, queries=None):
    spec = {"display": {"name": title}, "plugin": plugin}
    if queries is not None:
        spec["queries"] = queries
    return {"kind": "Panel", "spec": spec}


def panel_id(title, panels):
    """A panel key from the title, unique among `panels` (`-2`, `-3`, ... on a clash)."""
    base = slug(title, 40)
    pid, n = base, 2
    while pid in panels:
        pid, n = f"{base}-{n}", n + 1
    return pid


def table_plugin():
    """A TimeSeriesTable plugin. Its Perses spec is closed (perses/plugins time-series-table.cue: `selection`,
    `actions`), so no unit or format can be set."""
    return {"kind": "TimeSeriesTable", "spec": {}}


def markdown_panel(title, text):
    return panel(title, {"kind": "Markdown", "spec": {"text": text}})


def promql_query(expr, series_name_format=None):
    spec = {"query": expr}
    if series_name_format:
        spec["seriesNameFormat"] = series_name_format
    return {"kind": "TimeSeriesQuery", "spec": {"plugin": {"kind": "PrometheusTimeSeriesQuery", "spec": spec}}}


def grid(items, title=None):
    spec = {"items": items}
    if title:
        spec["display"] = {"title": title, "collapse": {"open": True}}
    return {"kind": "Grid", "spec": spec}


class AutoLayout:
    """Places panels left to right on the 24-column Perses grid, wrapping to new rows."""

    def __init__(self):
        self.x = self.y = self.row_h = 0

    def next(self, w, h):
        if self.x + w > P_COLS:
            self.x, self.y, self.row_h = 0, self.y + self.row_h, 0
        pos = (self.x, self.y)
        self.x += w
        self.row_h = max(self.row_h, h)
        return pos


# ----------------------------------------------------------------- check rules
_DURATION = {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}


def seconds(d):
    """A duration string ("5m", "1h", "2d") in seconds."""
    return int(d[:-1]) * _DURATION[d[-1]]


def number(v):
    """A threshold as Dash0 writes it: "5", not "5.0". None stays None."""
    if v is None:
        return None
    f = float(v)
    return str(int(f)) if f.is_integer() else str(f)


def duration(secs):
    """Seconds as a duration string in the largest whole unit: 3600 -> "1h", 90 -> "90s"."""
    s = int(secs)
    if s % 3600 == 0:
        return f"{s // 3600}h"
    if s % 60 == 0:
        return f"{s // 60}m"
    return f"{s}s"


def check_rule(source, name, alert, expr, summary, description, critical, degraded=None,
               labels=None, source_id="", review_notes=None, enabled=True, approximation_notes=None):
    """A PrometheusRule with one group and one rule, as Dash0 and its Terraform provider expect.

    `expr` already ends with `<comparison> $__threshold`, built with core.promql.with_threshold. `review_notes` (when given) means the
    translation needs a human: the rule is created disabled and the notes lead its description.
    `enabled=False` creates the rule disabled without review text (it was disabled in the source).
    `approximation_notes` (when given) means the translation is approximate: the rule is created disabled, to be
    enabled once someone has checked it, and the notes lead its description. An approximation can page on a
    condition the source never alerted on, so no approximated rule starts enabled.
    Returns (doc, notes) where notes are adjustments the caller should report."""
    notes = []
    # Dash0: windows over 70 minutes need an evaluation interval of at least 5 minutes
    longest = max([seconds(d) for d in re.findall(r"\[(\d+[smhdw])(?::[^\]]*)?\]", expr)] or [0])
    interval = "5m0s" if longest > 70 * 60 else "1m0s"
    if interval != "1m0s":
        notes.append("evaluation interval raised to 5m (Dash0 requires it for windows over 70m)")
    annotations = {
        "summary": summary,
        "description": description,
        "dash0-threshold-critical": critical,
        "dash0-enabled": ("false" if review_notes is not None or approximation_notes is not None or not enabled
                          else "true"),
    }
    if degraded is not None:
        annotations["dash0-threshold-degraded"] = degraded
    if review_notes is not None:
        annotations["description"] = ("[MIGRATION: needs review, created disabled] " + "; ".join(review_notes + notes)
                                      + " | " + description)
    elif approximation_notes is not None:
        annotations["description"] = ("[MIGRATION: approximated, created disabled; enable after checking] "
                                      + "; ".join(approximation_notes + notes) + " | " + description)
    doc = {
        "apiVersion": "monitoring.coreos.com/v1",
        "kind": "PrometheusRule",
        "metadata": {"name": slug(name)},
        "spec": {"groups": [{
            # Dash0 shows rules as "<group> - <alert>", so the group names the source
            "name": source.key,
            "interval": interval,
            "rules": [{
                "alert": alert,
                "expr": expr,
                "for": "0s",
                "keep_firing_for": "0s",
                "annotations": annotations,
                "labels": {"migrated_from": source.key, "source_id": str(source_id or ""), **(labels or {})},
            }],
        }]},
    }
    return doc, notes


# ------------------------------------------------------------ synthetic checks
def synthetic_check(source, name, request, critical_assertions, interval, locations, retries,
                    enabled=True, labels=None, source_id="", degraded_assertions=None):
    """A Dash0SyntheticCheck running an HTTP request. Notification channels are filled in by Terraform."""
    return {
        "kind": "Dash0SyntheticCheck",
        "metadata": {"name": slug(name), "annotations": {"dash0.com/folder-path": folder(source)}},
        "spec": {
            "enabled": enabled,
            "display": {"name": name},
            "labels": {"migrated_from": source.key, "source_id": str(source_id or ""), **(labels or {})},
            "notifications": {"channels": []},
            "plugin": {
                "display": {"name": name},
                "kind": "http",
                "spec": {"request": request,
                         "assertions": {"criticalAssertions": critical_assertions,
                                        "degradedAssertions": list(degraded_assertions or [])}},
            },
            "retries": retries,
            "schedule": {"interval": interval, "locations": locations, "strategy": "all_locations"},
        },
    }
