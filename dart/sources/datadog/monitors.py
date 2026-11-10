"""Datadog monitors -> Dash0 check rules (PrometheusRule format, one group / one rule)."""
import json
import math
import re

from ...core import assets
from ...core.eventquery import SPAN_DURATION_METRIC, build
from ...core.promql import to_label, with_threshold
from . import ddquery as dq, spans
from .logs import Untranslatable as LogsUntranslatable, group_label, logs_selectors

_METRIC_MON = re.compile(
    r"^\s*(?P<tagg>avg|sum|min|max|last|percentile)\((?P<win>last_\w+)\)\s*:\s*(?P<expr>.+?)\s*"
    r"(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$", re.S)
_CHANGE_MON = re.compile(
    r"^\s*(?P<fn>pct_change|change)\(\s*(?P<tagg>avg|sum|min|max|last)\((?P<win>last_\w+)\)\s*,\s*(?P<shift>last_\w+)\s*\)\s*:\s*"
    r"(?P<expr>.+?)\s*(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$", re.S)
_LOG_MON = re.compile(
    r'^\s*logs\("(?P<q>(?:[^"\\]|\\.)*)"\)(?P<chain>(?:\.\w+\([^)]*\))*)\s*(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$', re.S)
_SPAN_MON = re.compile(
    r'^\s*trace-analytics\("(?P<q>(?:[^"\\]|\\.)*)"\)(?P<chain>(?:\.\w+\([^)]*\))*)\s*(?P<cmp>>=|<=|>|<|==|!=)\s*(?P<thr>-?[\d.eE+]+)\s*$', re.S)
_HANDLE = re.compile(r"(?<![\w.])@((?:slack|pagerduty|opsgenie|webhook|teams|microsoft)-[\w\-]+|[\w.+\-]+@[\w\-]+(?:\.[\w\-]+)+)")
SUPPORTED_TYPES = {"metric alert", "query alert", "log alert", "trace-analytics alert"}


def window(w):
    """last_5m -> 5m, last_1h -> 1h, last_1d -> 1d, last_1w -> 1w"""
    m = re.fullmatch(r"last_(\d+)([smhdw])", w)
    if not m or int(m.group(1)) == 0:
        raise dq.TranslationError(f"unsupported window {w}")
    if int(m.group(1)) * {"s": 1, "m": 60, "h": 3600, "d": 86400, "w": 604800}[m.group(2)] > 90 * 86400:
        raise dq.TranslationError(f"window {w} is longer than 90 days")
    return m.group(1) + m.group(2)


def parse_handles(message):
    """Notification handles in a message, each once (alert and recovery blocks often repeat them)."""
    channels = []
    for h in dict.fromkeys(_HANDLE.findall(message if isinstance(message, str) else "")):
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


def convert_message(msg, mapping, warning=None, kind="otel", metric=None):
    """DD monitor template -> Prometheus alert template. `kind` "apm" names tags as span labels
    (`{{resource_name.name}}` -> dash0_operation_name) for span and trace.* monitors."""
    msg = msg if isinstance(msg, str) else ""
    text = _HANDLE.sub("", msg or "")
    text = re.sub(r"\{\{\s*[#^/]\s*\w+(?:\s+[^}]*)?\}\}", "", text)       # {{#is_alert}} {{/is_warning}} ...
    text = re.sub(r"\{\{\s*value\s*\}\}", '{{ $value | printf "%.2f" }}', text)
    text = re.sub(r"\{\{\s*threshold\s*\}\}", "{{ $__threshold }}", text)
    text = re.sub(r"\{\{\s*warn_threshold\s*\}\}", assets.number(warning) if warning is not None else "the warning threshold", text)

    def tag(m):
        key = m.group(1)
        key = re.sub(r"^log\.attributes\.", "", key)
        return "{{ $labels." + to_label(mapping.attr(key, kind, metric)) + " }}"
    text = re.sub(r"\{\{\s*([\w.\-]+?)\.name\s*\}\}", tag, text)
    text = re.sub(r"\{\{\s*(log\.attributes\.[\w.\-]+)\s*\}\}", tag, text)
    return re.sub(r"[ \t]+", " ", text).strip()



def _finite(v):
    """A threshold Dash0 can compare against: a finite number (`90`, `"0.5"`), not `inf`, `nan` or text."""
    try:
        return not isinstance(v, bool) and math.isfinite(float(v))
    except (TypeError, ValueError):
        return False

class MonitorConverter:
    def __init__(self, mapping, metric_types, source, metric_units=None):
        self.mapping = mapping
        self.metric_types = metric_types
        self.metric_units = metric_units or {}
        self.source = source

    def convert(self, mon):
        """-> (rule_doc or None, report_entry). One monitor the converter cannot handle becomes an entry for
        review; it never stops the run."""
        try:
            return self._convert(mon)
        except Exception as e:  # noqa: BLE001  (a converter bug must not abort the whole migration)
            return None, {"name": mon.get("name", "untitled"), "id": mon.get("id"), "type": str(mon.get("type")),
                          "query": str(mon.get("query") or ""), "status": "manual", "promql": None,
                          "notes": [f"DART could not convert this ({type(e).__name__}: {e}); left for review. Please report it with the original query"],
                          "channels": parse_handles(mon.get("message"))}

    def _convert(self, mon):
        name = mon.get("name", "untitled")
        query = mon.get("query") if isinstance(mon.get("query"), str) else ""
        entry = {"name": name, "id": mon.get("id"), "type": str(mon.get("type") or ""), "query": query,
                 "status": "translated", "notes": [], "promql": None, "channels": parse_handles(mon.get("message"))}
        if mon.get("type") not in SUPPORTED_TYPES:
            entry["status"] = "manual"
            entry["notes"].append(_unsupported_reason(mon.get("type")) if mon.get("type") else
                                  "the monitor has no type; no rule created")
            return None, entry
        if not query.strip():
            entry["status"] = "manual"
            entry["notes"].append("the monitor has no query; no rule created")
            return None, entry
        try:
            expr, cmp_, notes, status = self._expr(mon)
        except dq.Untranslatable as e:
            entry["status"] = "manual"
            entry["notes"].append(f"{e}; no rule created")
            return None, entry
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
        entry["promql"] = with_threshold(expr, cmp_)
        opts = mon.get("options") if isinstance(mon.get("options"), dict) else {}
        thr = opts.get("thresholds") if isinstance(opts.get("thresholds"), dict) else {}
        crit, warn = thr.get("critical"), thr.get("warning")
        if crit is None:
            m = re.search(r"(-?[\d.eE+]+)\s*$", query)
            crit = m and m.group(1)
        for k, v in (("critical", crit), ("warning", warn)):
            if v is not None and not _finite(v):
                entry["status"] = "manual"
                entry["notes"].append(f"the `{k}` threshold `{v}` is not a finite number; no rule created")
                entry["promql"] = None
                return None, entry
        for k in ("critical_recovery", "warning_recovery"):
            if thr.get(k) is not None:
                entry["notes"].append(f"recovery threshold `{k}={thr[k]}` not carried over: the Dash0 check rule "
                                      "recovers as soon as the value is back past its threshold")
                if entry["status"] == "translated":
                    entry["status"] = "approximated"
        for k in ("notify_no_data", "require_full_window", "evaluation_delay", "new_group_delay", "renotify_interval",
                  "threshold_windows"):
            if opts.get(k):
                shown = json.dumps(opts[k], sort_keys=True) if isinstance(opts[k], (dict, list)) else opts[k]
                entry["notes"].append(f"option `{k}={shown}` not carried over; review in Dash0")
                if entry["status"] == "translated":   # the alert no longer behaves the same (#32)
                    entry["status"] = "approximated"

        kind = "apm" if mon.get("type") == "trace-analytics alert" or re.search(r"\btrace\.", mon.get("query") or "") \
            else "otel"
        # the first metric decides per-metric tag names (metric_tags) in the message, as in the rule's labels
        first = re.search(r"(?:\b(?:avg|sum|min|max|count|p\d+(?:\.\d+)?):)?([A-Za-z_][\w.]*)\{", mon.get("query") or "")
        metric = first.group(1) if first and mon.get("type") in ("metric alert", "query alert") else None
        labels = {}
        for t in mon.get("tags") or []:
            if ":" in t:
                k, v = t.split(":", 1)
                labels[to_label(k)] = v
        doc, adjustments = assets.check_rule(
            self.source, name, plain_name(name), entry["promql"],
            summary=convert_message(name, self.mapping, kind=kind, metric=metric) or plain_name(name),
            description=(convert_message(mon.get("message"), self.mapping, warn, kind=kind, metric=metric)
                         or convert_message(name, self.mapping, kind=kind, metric=metric) or plain_name(name)),
            critical=assets.number(crit), degraded=assets.number(warn) if warn is not None else None,
            labels=labels, source_id=mon.get("id", ""),
            review_notes=list(entry["notes"]) if status == "manual" else None,
            approximation_notes=list(entry["notes"]) if status != "manual" and entry["status"] == "approximated" else None)
        entry["notes"].extend(adjustments)
        return doc, entry

    def _expr(self, mon):
        q = mon.get("query", "")
        if mon["type"] == "log alert":
            return self._log_expr(q)
        if mon["type"] == "trace-analytics alert":
            return self._span_expr(q)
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
                     time_agg=None if tagg == "percentile" else tagg, metric_types=self.metric_types,
                     metric_units=self.metric_units, offset=offset)
        pq = dq.translate_monitor(dq.parse(text), ctx)
        if pq.scalar:
            raise dq.TranslationError("the query has no metric")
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
        groups = [group_label(g, self.mapping) for g in chain.get("by", "").split(",") if g.strip().strip('"')]
        win = chain.get("last", '"5m"').strip('"')
        if not re.fullmatch(r"\d+[smhdw]", win):
            raise dq.TranslationError(f"log monitor window `{win}` is not a duration")
        try:
            sels = logs_selectors(m.group("q").replace('\\"', '"'), self.mapping, notes)
        except LogsUntranslatable as e:
            raise dq.Untranslatable(str(e)) from None
        by = f" by ({', '.join(groups)})" if groups else ""
        expr = f"sum{by} ({dq._each(lambda s: f'increase({s}[{win}])', sels)})"
        if not groups and m.group("cmp") in ("<", "<="):
            expr = f"(({expr}) or vector(0))"   # no matching logs is a count of 0, as in Datadog
        return expr, m.group("cmp"), notes, ("approximated" if notes else status)


    def _span_expr(self, q):
        """trace-analytics("search").rollup("count"|"avg","@duration"|"pc95","@duration").by(...).last("5m")"""
        m = _SPAN_MON.match(q)
        if not m:
            raise dq.TranslationError("unrecognised trace-analytics monitor query")
        rollup, by, win = _chain(m)
        eq, notes = spans.event_query(rollup[0], rollup[1] if len(rollup) > 1 else None,
                                      spans.parse_span_search(m.group("q").replace('\\"', '"'), self.mapping),
                                      spans.group_keys(by, self.mapping))
        # a "below N" count must fire on silence: no spans is a count of 0, as in Datadog
        fill = m.group("cmp") in ("<", "<=") and eq.fn == "count" and not eq.group_by
        try:
            built = build(eq, win, fill_zero=fill, latency_metric=SPAN_DURATION_METRIC)
        except ValueError as e:
            raise dq.Untranslatable(str(e)) from None
        expr = built.expr
        if built.unit == "seconds":   # Datadog's @duration (and so the threshold) is in nanoseconds
            expr = f"1e9 * {expr}"
            notes.append("span duration in nanoseconds, as Datadog's threshold")
        return expr, m.group("cmp"), notes, "approximated"

def _chain(m):
    """`.rollup("count").by("a","b").last("5m")` -> {"rollup": [...], "by": [...], "last": "5m"}"""
    chain = {k: [a.strip().strip('"') for a in v.split(",") if a.strip().strip('"')]
             for k, v in re.findall(r'\.(\w+)\(([^)]*)\)', m.group("chain"))}
    win = (chain.get("last") or ["5m"])[0]
    if not re.fullmatch(r"\d+[smhdw]", win):
        raise dq.TranslationError(f"monitor window `{win}` is not a duration")
    return chain.get("rollup") or ["count"], chain.get("by") or [], win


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
    }.get(t, f"monitor type `{t}` is not supported by the converter")
