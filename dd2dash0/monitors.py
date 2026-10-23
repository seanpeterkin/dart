"""Datadog monitors -> Dash0 check rules (PrometheusRule format, one group / one rule)."""
import re

from . import ddquery as dq
from .dashboards import slug
from .logs import logs_selector
from .mapping import to_label

_METRIC_MON = re.compile(
    r"^\s*(?P<tagg>avg|sum|min|max|last|percentile)\((?P<win>last_\w+)\)\s*:\s*(?P<expr>.+?)\s*"
    r"(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$", re.S)
_CHANGE_MON = re.compile(
    r"^\s*(?P<fn>pct_change|change)\(\s*(?P<tagg>avg|sum|min|max|last)\((?P<win>last_\w+)\)\s*,\s*(?P<shift>last_\w+)\s*\)\s*:\s*"
    r"(?P<expr>.+?)\s*(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$", re.S)
_LOG_MON = re.compile(
    r'^\s*logs\("(?P<q>(?:[^"\\]|\\.)*)"\)(?P<chain>(?:\.\w+\([^)]*\))*)\s*(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$', re.S)
_HANDLE = re.compile(r"(?<![\w.])@((?:slack|pagerduty|opsgenie|webhook|teams|microsoft)-[\w\-]+|[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+)")
SUPPORTED_TYPES = {"metric alert", "query alert", "log alert"}


def window(w):
    """last_5m -> 5m, last_1h -> 1h, last_1d -> 1d, last_1w -> 1w"""
    m = re.match(r"last_(\d+)([smhdw])", w)
    if not m:
        raise dq.TranslationError(f"unsupported window {w}")
    return m.group(1) + m.group(2)


def parse_handles(message):
    channels = []
    for h in _HANDLE.findall(message or ""):
        if "@" in h:
            channels.append({"handle": f"@{h}", "type": "email_v2", "target": h})
            continue
        kind = h.split("-", 1)[0].lower()
        target = h.split("-", 1)[1] if "-" in h else h
        ctype = {"slack": "slack", "pagerduty": "pagerduty", "opsgenie": "opsgenie", "webhook": "webhook",
                 "teams": "teams", "microsoft": "teams"}.get(kind)
        if ctype:
            channels.append({"handle": f"@{h}", "type": ctype, "target": target})
    return channels


def plain_name(name):
    """Monitor name with Datadog template variables turned into plain words.

    Rule names cannot be templated: `High CPU on {{host.name}}` -> `High CPU on host`."""
    text = re.sub(r"\{\{\s*[#^/]\s*\w+(?:\s+[^}]*)?\}\}", "", name or "")
    text = re.sub(r"\{\{\s*([\w.\-]+?)(?:\.name)?\s*\}\}", lambda m: re.sub(r"[._]", " ", m.group(1)), text)
    return re.sub(r"\s+", " ", text).strip() or "untitled"


def convert_message(msg, mapping, warning=None):
    """DD monitor template -> Prometheus alert template."""
    text = _HANDLE.sub("", msg or "")
    text = re.sub(r"\{\{\s*[#^/]\s*\w+(?:\s+[^}]*)?\}\}", "", text)       # {{#is_alert}} {{/is_warning}} ...
    text = re.sub(r"\{\{\s*value\s*\}\}", '{{ $value | printf "%.2f" }}', text)
    text = re.sub(r"\{\{\s*threshold\s*\}\}", "{{ $__threshold }}", text)
    text = re.sub(r"\{\{\s*warn_threshold\s*\}\}", _num(warning) if warning is not None else "the warning threshold", text)

    def tag(m):
        key = m.group(1)
        key = re.sub(r"^log\.attributes\.", "", key)
        return "{{ $labels." + to_label(mapping.attr(key)) + " }}"
    text = re.sub(r"\{\{\s*([\w.\-]+?)\.name\s*\}\}", tag, text)
    text = re.sub(r"\{\{\s*(log\.attributes\.[\w.\-]+)\s*\}\}", tag, text)
    return re.sub(r"[ \t]+", " ", text).strip()


class MonitorConverter:
    def __init__(self, mapping, metric_types, dataset=None):
        self.mapping = mapping
        self.metric_types = metric_types
        self.dataset = dataset

    def convert(self, mon):
        """-> (rule_doc or None, report_entry)"""
        name = mon.get("name", "untitled")
        entry = {"monitor": name, "id": mon.get("id"), "type": mon.get("type"), "query": mon.get("query"),
                 "status": "translated", "notes": [], "promql": None, "channels": parse_handles(mon.get("message"))}
        if mon.get("type") not in SUPPORTED_TYPES:
            entry["status"] = "manual"
            entry["notes"].append(_unsupported_reason(mon.get("type")))
            return None, entry
        try:
            expr, cmp_, notes, status = self._expr(mon)
        except dq.TranslationError as e:
            entry["status"] = "manual"
            entry["notes"].append(f"query not parseable: {e}")
            return None, entry
        if expr is None:  # no faithful Dash0 expression; do not create a rule that measures something else
            entry["status"] = "manual"
            entry["notes"].extend(notes)
            return None, entry
        entry["notes"].extend(notes)
        entry["status"] = status
        entry["promql"] = f"{expr} {cmp_} $__threshold"
        opts = mon.get("options") or {}
        thr = opts.get("thresholds") or {}
        crit, warn = thr.get("critical"), thr.get("warning")
        if crit is None:
            m = re.search(r"(-?[\d.eE+]+)\s*$", mon.get("query", ""))
            crit = m and m.group(1)
        for k in ("notify_no_data", "require_full_window", "evaluation_delay", "new_group_delay", "renotify_interval",
                  "threshold_windows"):
            if opts.get(k):
                entry["notes"].append(f"option `{k}={opts[k]}` not carried over; review in Dash0")

        annotations = {
            "summary": convert_message(name, self.mapping) or plain_name(name),
            "description": (convert_message(mon.get("message"), self.mapping, warn)
                            or convert_message(name, self.mapping) or plain_name(name)),
            "dash0-threshold-critical": _num(crit),
            "dash0-enabled": "false" if status == "manual" else "true",
        }
        if warn is not None:
            annotations["dash0-threshold-degraded"] = _num(warn)
        labels = {"migrated_from": "datadog", "datadog_monitor_id": str(mon.get("id", ""))}
        for t in mon.get("tags") or []:
            if ":" in t:
                k, v = t.split(":", 1)
                labels[to_label(k)] = v
        rule_name = slug(name)
        # Dash0: windows > 70m need an evaluation interval >= 5m
        longest = max([_secs(d) for d in re.findall(r"\[(\d+[smhdw])(?::[^\]]*)?\]", expr)] or [0])
        interval = "5m0s" if longest > 70 * 60 else "1m0s"
        if interval != "1m0s":
            entry["notes"].append("evaluation interval raised to 5m (Dash0 requires it for windows over 70m)")
        doc = {
            "apiVersion": "monitoring.coreos.com/v1",
            "kind": "PrometheusRule",
            "metadata": {"name": rule_name},
            "spec": {"groups": [{
                # Dash0 shows rules as "<group> - <alert>", so the group names the source
                "name": "datadog",
                "interval": interval,
                "rules": [{
                    "alert": plain_name(name),
                    "expr": entry["promql"],
                    "for": "0s",
                    "keep_firing_for": "0s",
                    "annotations": annotations,
                    "labels": labels,
                }],
            }]},
        }
        if status == "manual":
            annotations["description"] = ("[MIGRATION: needs review, created disabled] " + "; ".join(entry["notes"])
                                           + " | " + annotations["description"])
        return doc, entry

    def _expr(self, mon):
        q = mon.get("query", "")
        if mon["type"] == "log alert":
            return self._log_expr(q)
        m = _CHANGE_MON.match(q)
        if m:
            w = window(m.group("win"))
            shift = window(m.group("shift"))
            cur, notes, status = self._metric_expr(m.group("expr"), m.group("tagg"), w)
            prev, _, _ = self._metric_expr(m.group("expr"), m.group("tagg"), w, offset=shift)
            if m.group("fn") == "pct_change":
                expr = f"100 * (({cur}) - ({prev})) / ({prev})"
            else:
                expr = f"({cur}) - ({prev})"
            return expr, m.group("cmp"), notes, status
        m = _METRIC_MON.match(q)
        if not m:
            raise dq.TranslationError(f"unrecognised monitor query shape: {q[:80]}")
        expr, notes, status = self._metric_expr(m.group("expr"), m.group("tagg"), window(m.group("win")))
        return expr, m.group("cmp"), notes, status

    def _metric_expr(self, text, tagg, win, offset=""):
        ctx = dq.Ctx(mapping=self.mapping, mode="monitor", window=win,
                     time_agg=None if tagg == "percentile" else tagg, metric_types=self.metric_types, offset=offset)
        pq = dq.translate(dq.parse(text), ctx)
        return pq.expr, ctx.notes, ctx.status

    def _log_expr(self, q):
        m = _LOG_MON.match(q)
        if not m:
            raise dq.TranslationError("unrecognised log monitor query")
        notes, status = [], "translated"
        chain = dict(re.findall(r'\.(\w+)\(([^)]*)\)', m.group("chain")))
        rollup = [a.strip().strip('"') for a in chain.get("rollup", '"count"').split(",")]
        if rollup[0] != "count":
            notes.append(f"log `{rollup[0]}` over a measure has no Dash0 query equivalent; no rule created. "
                         "Create a log-derived metric (signal to metrics) and alert on that")
            return None, m.group("cmp"), notes, "manual"
        groups = [to_label(self.mapping.log_field(g.strip().strip('"'))) for g in chain.get("by", "").split(",") if g.strip().strip('"')]
        win = chain.get("last", '"5m"').strip('"')
        sel = logs_selector(m.group("q").replace('\\"', '"'), self.mapping, notes)
        by = f" by ({', '.join(groups)})" if groups else ""
        return f"sum{by} (increase({sel}[{win}]))", m.group("cmp"), notes, status


def _secs(d):
    return int(d[:-1]) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[d[-1]]


def _num(v):
    if v is None:
        return None
    f = float(v)
    return str(int(f)) if f.is_integer() else str(f)


def _unsupported_reason(t):
    return {
        "composite": "composite monitors combine other monitors; recreate as one PromQL expression with `and`/`or`",
        "service check": "service checks are an Agent concept; use an OTel receiver metric or a Dash0 synthetic check",
        "synthetics alert": "recreate as a Dash0 synthetic check (dash0_synthetic_check)",
        "slo alert": "migrate the SLO (dash0_slo) and alert on its burn rate",
        "event alert": "Datadog events: send them as OTel logs and alert on dash0.logs",
        "event-v2 alert": "Datadog events: send them as OTel logs and alert on dash0.logs",
        "process alert": "process checks: use hostmetrics process scraper metrics",
        "rum alert": "RUM monitors need the Dash0 Web SDK data",
        "trace-analytics alert": "span-based monitor: rewrite on dash0.spans",
    }.get(t, f"monitor type `{t}` is not supported by the converter")
