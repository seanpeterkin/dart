"""Sentry detectors (monitors) -> Dash0 check rules; every other detector type is reported, never dropped.

A metric_issue detector with static thresholds becomes a check rule: its query goes through
query.translate and eventquery.build, the comparison through promql.with_threshold, the priorities
through assets.check_rule (HIGH -> critical, MEDIUM -> degraded). Anything that cannot be carried over
faithfully is manual (no rule) or approximated with a note; an absent field is never given a value.
"""
import math
from dataclasses import dataclass
from decimal import Decimal
from typing import Optional, Tuple

from ...core import assets
from ...core.eventquery import build
from ...core.model import Asset, SourceInfo
from ...core.promql import with_threshold
from .fields import APPROXIMATED, MANUAL, TRANSLATED, environment_filter
from .options import SentryOptions, project_filter, resolve_project
from .query import QUERY_MISSING, translate, worse

METRIC = "metric_issue"
UPTIME = "uptime_domain_failure"
CRON = "monitor_check_in_failure"
ISSUE_TYPES = ("error", "issue_stream")   # Q2 (seanpeterkin/dart#14): one manual entry per detector
CHECK_RULES, SYNTHETIC_CHECKS = "check_rules", "synthetic_checks"

# Sentry DetectorPriorityLevel; OK (0) is the resolve condition
OK, LOW, MEDIUM, HIGH = 0, 25, 50, 75
_PRIORITY = {HIGH: "HIGH", MEDIUM: "MEDIUM", LOW: "LOW"}
_OPS = {"gt": ">", "gte": ">=", "lt": "<", "lte": "<="}
_RESOLVE_OP = {"gt": "lte", "gte": "lt", "lt": "gte", "lte": "gt"}   # the OK condition that mirrors each op
_BELOW = ("lt", "lte")
_FILL_FNS = ("count", "rate", "error_ratio")
_THRESHOLD_TYPE = {0: "above", 1: "below", 2: "above and below"}
_ISSUE_NOTE = "Sentry issue semantics (grouping, first-seen, regression) have no Dash0 equivalent"
_CRON_NOTE = "Dash0 has no heartbeat/cron check; recreate as a log/span absence alert or keep in Sentry"
_UPTIME_NOTE = "uptime conversion not available yet"


@dataclass(frozen=True)
class Ctx:
    source: SourceInfo
    opts: SentryOptions
    projects: Optional[list]   # projects.json; None = not exported


class _Refused(Exception):
    """The detector cannot become a rule; the message is the report note."""


def _positive_int(v):
    return isinstance(v, int) and not isinstance(v, bool) and v > 0


def _number(v):
    """A finite int or float (bool, nan and inf are not thresholds)."""
    return isinstance(v, (int, float)) and not isinstance(v, bool) and math.isfinite(v)


_SQ = ("dataSources", 0, "queryObj", "snubaQuery")
_STRING, _LIST, _OBJECT, _INTEGER = (str,), (list,), (dict,), (int,)
_EXPECTED = {_STRING: "a string", _LIST: "a list", _OBJECT: "an object", _INTEGER: "an integer",
             (str, int): "a string or an integer"}
# Every metric_issue field the converter reads, in reading order (parents before children), with the
# types it can use. Absent (missing or null) passes here: each absence gets its own note later.
_SHAPE = (
    (("projectId",), (str, int)), (("config",), _OBJECT), (("config", "detectionType"), _STRING),
    (("dataSources",), _LIST), (("dataSources", 0), _OBJECT), (("dataSources", 0, "queryObj"), _OBJECT),
    (_SQ, _OBJECT), (_SQ + ("dataset",), _STRING), (_SQ + ("eventTypes",), _LIST),
    (_SQ + ("aggregate",), _STRING), (_SQ + ("query",), _STRING), (_SQ + ("environment",), _STRING),
    (("conditionGroup",), _OBJECT), (("conditionGroup", "logicType"), _STRING),
    (("conditionGroup", "conditions"), _LIST),
)
_CONDITION = (("type", _STRING), ("conditionResult", _INTEGER))
_ANOMALY = (("sensitivity", _STRING), ("thresholdType", _INTEGER), ("seasonality", _STRING))


def _at(obj, path):
    """The value at `path`, or None when it (or a parent) is absent; parents are checked before children."""
    for k in path:
        if isinstance(k, int):
            obj = obj[k] if isinstance(obj, list) and len(obj) > k else None
        else:
            obj = obj.get(k) if isinstance(obj, dict) else None
        if obj is None:
            return None
    return obj


def _dotted(path):
    out = ""
    for k in path:
        out += f"[{k}]" if isinstance(k, int) else (f".{k}" if out else k)
    return out


def _wrong(where, value, kinds):
    """A note when `value` is present but not of `kinds`; None when it fits or is absent."""
    if value is None or (isinstance(value, kinds) and not isinstance(value, bool)):
        return None
    return f"`{where}` is {type(value).__name__}, expected {_EXPECTED[kinds]}"


def _shape_error(det):
    """The one shape check of a metric_issue detector: the first field the converter reads that has a type
    it cannot use, as a report note (manual); None when every field fits. Values are checked later."""
    for path, kinds in _SHAPE:
        note = _wrong(_dotted(path), _at(det, path), kinds)
        if note:
            return note
    types = _at(det, _SQ + ("eventTypes",)) or []
    if not all(isinstance(t, str) for t in types):
        return f"`{_dotted(_SQ + ('eventTypes',))}` must list strings, got {types!r}"
    for i, cond in enumerate(_at(det, ("conditionGroup", "conditions")) or []):
        where = f"conditionGroup.conditions[{i}]"
        if not isinstance(cond, dict):   # an element of the list: null is malformed, not absent
            return f"`{where}` is {type(cond).__name__}, expected an object"
        note = next((n for k, kinds in _CONDITION for n in [_wrong(f"{where}.{k}", cond.get(k), kinds)] if n), None)
        if note:
            return note
        value = cond.get("comparison")
        if cond.get("type") in _OPS and not _number(value):
            return f"`{where}.comparison`: threshold {value!r} is not a finite number"
        if cond.get("type") == "anomaly_detection" and value is not None:
            note = _wrong(f"{where}.comparison", value, _OBJECT) or next(
                (n for k, kinds in _ANOMALY for n in [_wrong(f"{where}.comparison.{k}", value.get(k), kinds)] if n),
                None)
            if note:
                return note
    return None


def _name(item, kind):
    """(name, notes): a missing name is shown with the id, and said so."""
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        return name, []
    return f"Sentry {kind} {item.get('id')}", ["name missing from export"]


def _query_obj(det):
    sources = det.get("dataSources")
    first = sources[0] if isinstance(sources, list) and sources and isinstance(sources[0], dict) else {}
    q = first.get("queryObj")
    return q if isinstance(q, dict) else {}


def _entry(det, name, type_, query, status, notes):
    return {"name": name, "id": det.get("id"), "type": type_, "query": query, "status": status, "notes": notes,
            "promql": None}


def convert_detector(det, ctx: Ctx) -> Tuple[str, Asset]:
    """-> (result kind, Asset). Never raises on detector content; every detector gets an entry."""
    t = det.get("type")
    if t == METRIC:
        return CHECK_RULES, _metric(det, ctx)
    name, notes = _name(det, "detector")
    sid = str(det.get("id", ""))
    if t == UPTIME:
        entry = {"name": name, "id": det.get("id"), "type": "uptime", "url": _query_obj(det).get("url"),
                 "status": MANUAL, "notes": notes + [_UPTIME_NOTE]}
        return SYNTHETIC_CHECKS, Asset(name=name, source_id=sid, report=entry)
    if t == CRON:
        cfg = _query_obj(det).get("config")
        cfg = cfg if isinstance(cfg, dict) else {}
        sched = cfg.get("schedule")
        sched = " ".join(str(x) for x in sched) if isinstance(sched, list) else sched
        query = " ".join(str(p) for p in (cfg.get("schedule_type"), sched) if p not in (None, ""))
        entry = _entry(det, name, "cron", query, MANUAL, notes + [_CRON_NOTE])
    elif t in ISSUE_TYPES:
        entry = _entry(det, name, t, "", MANUAL, notes + [_ISSUE_NOTE])
    else:
        shown = t if isinstance(t, str) and t else "unknown"
        entry = _entry(det, name, shown, "", MANUAL,
                       notes + [f"Sentry detector type `{shown}` has no Dash0 equivalent"])
    return CHECK_RULES, Asset(name=name, source_id=sid, report=entry)


def workflow_entry(wf) -> Asset:
    """C1: a workflow (alert) is reported for review; its actions become channels in a later phase."""
    name, notes = _name(wf, "workflow")
    entry = _entry(wf, name, "workflow", "", MANUAL,
                   notes + ["alert workflows and their notifications are converted in a later release"])
    return Asset(name=name, source_id=str(wf.get("id", "")), report=entry)


# ------------------------------------------------------------------ metric_issue
def _describe(sq, window):
    """The Sentry query as the report shows it; a missing or malformed part is named, not rendered as None."""
    def text(key, missing):
        v = sq.get(key)
        return v if isinstance(v, str) and v else missing
    env = sq.get("environment")
    parts = [p for p in (text("query", ""), f"environment:{env}" if isinstance(env, str) and env else "") if p]
    out = f"{text('dataset', '(no dataset)')}: {text('aggregate', '(no aggregate)')}"
    out += f" | {' '.join(parts)}" if parts else ""
    return out + (f" over {assets.duration(window)}" if _positive_int(window) else "")


def _metric(det, ctx):
    name, notes = _name(det, "detector")
    config = det.get("config") if isinstance(det.get("config"), dict) else {}
    detection = config.get("detectionType")
    type_ = f"{METRIC}/{detection}" if isinstance(detection, str) and detection else METRIC
    sq = _query_obj(det).get("snubaQuery")
    sq = sq if isinstance(sq, dict) else None
    entry = _entry(det, name, type_, _describe(sq, sq.get("timeWindow")) if sq else "", TRANSLATED, notes)
    asset = Asset(name=name, source_id=str(det.get("id", "")), report=entry)

    def manual(note, promql=None):
        entry.update(status=MANUAL, promql=promql)
        entry["notes"].append(note)
        return asset

    shape = _shape_error(det)
    if shape:
        return manual(shape)
    if sq is None:
        return manual(QUERY_MISSING)
    window = sq.get("timeWindow")
    if window is None:
        return manual("timeWindow missing from export")
    if not _positive_int(window):
        return manual(f"timeWindow {window!r} is not a positive number of seconds")
    try:
        extra = _scope(det, sq, ctx)
    except _Refused as e:
        return manual(str(e))
    t = translate(sq.get("dataset"), sq.get("eventTypes"), sq.get("aggregate"), sq.get("query"), None, ctx.opts,
                  extra_filters=extra, projects=ctx.projects)
    entry["notes"].extend(t.notes)
    if t.status == MANUAL:
        return manual("query not translatable; no rule created")
    entry["status"] = t.status
    w = assets.duration(window)
    try:
        base = build(t.query, w)
    except ValueError as e:
        return manual(f"query not expressible in PromQL: {e}")

    if detection == "dynamic":
        return manual(_dynamic_note(det), base.expr)
    if detection == "percent":
        # Q1 (seanpeterkin/dart#14): is `comparison` the change in percent (10 = +10%) or 100±X (110)?
        # Until that is confirmed a percent detector is manual: the change expression is kept, no rule.
        return _percent(det, config, t.query, w, base.expr, manual)
    if detection is None:
        return manual("detectionType missing from export", base.expr)
    if detection != "static":
        return manual(f"detection type `{detection}` not supported", base.expr)

    try:
        levels = _levels(det.get("conditionGroup"), base.unit)
    except _Refused as e:
        return manual(str(e), base.expr)
    op, critical, degraded, level_notes, level_status = levels
    try:
        built = build(t.query, w, fill_zero=op in _BELOW and t.query.fn in _FILL_FNS)
    except ValueError as e:
        return manual(f"query not expressible in PromQL: {e}", base.expr)
    entry["status"] = worse(entry["status"], level_status)
    entry["notes"].extend(level_notes)
    enabled = det.get("enabled")
    if enabled is False:
        entry["notes"].append("disabled in Sentry")
    elif enabled is not True:
        entry["status"] = worse(entry["status"], APPROXIMATED)
        entry["notes"].append("enabled state missing from export; created disabled")
    entry["promql"] = with_threshold(built.expr, _OPS[op])
    description = det.get("description")
    description = description if isinstance(description, str) and description.strip() else name
    doc, adjustments = assets.check_rule(
        ctx.source, name, name, entry["promql"], summary=name, description=description,
        critical=critical, degraded=degraded, source_id=det.get("id", ""), enabled=enabled is True)
    entry["notes"].extend(adjustments)
    asset.doc = doc
    return asset


def _scope(det, sq, ctx):
    """[(filter, note)] for the detector's project and environment, added after the query's own filters."""
    pid = det.get("projectId")
    if pid in (None, ""):
        raise _Refused("projectId missing from export")
    slug, err = resolve_project(pid, ctx.projects)
    if err:
        raise _Refused(err)
    extra = [project_filter(slug, ctx.opts)]
    env = sq.get("environment")
    if env is not None:
        if not env or "*" in env:   # a string, by _shape_error
            raise _Refused(f"environment {env!r} is not an environment name")
        extra.append(environment_filter(env))
    return extra


def _shown(v, unit):
    return assets.number(v) + (" ms" if unit == "seconds" else "")


def _threshold(v, unit, notes):
    """A Sentry comparison as the Dash0 threshold string: span durations are ms in Sentry, seconds in Dash0."""
    if unit != "seconds":
        return assets.number(v)
    secs = assets.number(Decimal(str(v)) / 1000)
    notes.append(f"threshold {assets.number(v)} ms → {secs} s")
    return secs


def _levels(group, unit):
    """(op, critical, degraded, notes, status) from a static detector's conditions, or _Refused."""
    if group is None or group.get("conditions") is None:   # otherwise an object and a list, by _shape_error
        raise _Refused("conditions missing from export")
    if group.get("logicType") != "any":
        raise _Refused(f"condition logic `{group.get('logicType')}` not supported (only `any`)")
    alerting, resolve = {}, []
    for cond in group["conditions"]:   # _shape_error: objects, str type, int priority, finite thresholds
        prio, op, value = cond.get("conditionResult"), cond.get("type"), cond.get("comparison")
        if prio == OK:
            resolve.append(cond)
            continue
        if prio not in _PRIORITY:
            raise _Refused(f"condition priority {prio!r} not supported (HIGH 75, MEDIUM 50, LOW 25)")
        if op not in _OPS:
            raise _Refused(f"condition type `{op}` has no Dash0 threshold equivalent")
        if prio in alerting:
            raise _Refused(f"two {_PRIORITY[prio]} conditions")
        alerting[prio] = (op, value)
    if not alerting:
        raise _Refused("no alerting condition (only the resolve condition was exported)")
    ops = {op for op, _ in alerting.values()}
    if len(ops) > 1:
        raise _Refused(f"mixed comparison operators {', '.join(sorted(ops))}")
    op = ops.pop()
    order = sorted(alerting, reverse=True)   # HIGH first
    values = [alerting[p][1] for p in order]
    below = op in _BELOW   # "below" alerts need HIGH < MEDIUM < LOW, "above" alerts HIGH > MEDIUM > LOW
    if any(values[i] >= values[i + 1] if below else values[i] <= values[i + 1] for i in range(len(values) - 1)):
        shown = ", ".join(f"{_PRIORITY[p]} {_OPS[op]} {assets.number(alerting[p][1])}" for p in order)
        raise _Refused(f"thresholds out of order: {shown}")

    notes, status = [], TRANSLATED
    crit_p, deg_p = order[0], order[1] if len(order) > 1 else None
    if crit_p != HIGH:
        status = APPROXIMATED
        notes.append(f"Sentry {_PRIORITY[crit_p]} threshold {_shown(alerting[crit_p][1], unit)} becomes the Dash0 "
                     "critical threshold (no HIGH condition)")
    if deg_p == LOW:
        status = APPROXIMATED
        notes.append(f"Sentry LOW threshold {_shown(alerting[deg_p][1], unit)} becomes the Dash0 degraded threshold")
    for p in order[2:]:
        status = APPROXIMATED
        notes.append(f"Sentry {_PRIORITY[p]} threshold {_shown(alerting[p][1], unit)} not carried over "
                     "(Dash0 has two levels)")
    scaled = []
    critical = _threshold(alerting[crit_p][1], unit, scaled)
    degraded = _threshold(alerting[deg_p][1], unit, scaled) if deg_p is not None else None

    # Dash0 resolves past the lowest threshold it carries (degraded, else critical), not a dropped LOW one
    lowest = alerting[deg_p if deg_p is not None else crit_p][1]
    mirrors = len(resolve) == 1 and resolve[0].get("type") == _RESOLVE_OP[op] and resolve[0]["comparison"] == lowest
    if not resolve:
        status = APPROXIMATED
        notes.append("no resolve condition exported; Dash0 resolves when the threshold is no longer crossed")
    elif not mirrors:
        status = APPROXIMATED
        shown = ", ".join(f"{_shown(r['comparison'], unit) if _number(r.get('comparison')) else repr(r.get('comparison'))}"
                          f" ({r.get('type')})" for r in resolve)
        notes.append(f"resolve threshold {shown} not carried over; Dash0 resolves when the threshold is no longer "
                     "crossed")
    return op, critical, degraded, scaled + notes, status


def _dynamic_note(det):
    conds = _at(det, ("conditionGroup", "conditions")) or []   # shapes checked by _shape_error
    cmp_ = next((c.get("comparison") for c in conds if c.get("type") == "anomaly_detection"), None)
    if not isinstance(cmp_, dict):
        detail = "anomaly settings missing from export"
    else:
        tt = cmp_.get("thresholdType")
        detail = ", ".join([
            f"sensitivity {cmp_['sensitivity']}" if cmp_.get("sensitivity") else "sensitivity not exported",
            f"alerts {_THRESHOLD_TYPE[tt]} the expected range" if tt in _THRESHOLD_TYPE
            else f"threshold type {tt!r} unknown",
            f"seasonality {cmp_['seasonality']}" if cmp_.get("seasonality") else "seasonality not exported"])
    return f"Sentry anomaly detection ({detail}) has no Dash0 equivalent; base query kept, no rule created"


def _percent(det, config, query, w, base_expr, manual):
    delta = config.get("comparisonDelta")
    if not _positive_int(delta):
        what = "missing from export" if delta is None else f"{delta!r} is not a positive number of seconds"
        return manual(f"percent-change detector: comparisonDelta {what}; no rule created", base_expr)
    shift = assets.duration(delta)
    prev = build(query, w, offset=shift).expr
    expr = f"100 * (({base_expr}) - ({prev})) / ({prev})"
    conds = [c for c in _at(det, ("conditionGroup", "conditions")) or [] if c.get("conditionResult")]
    conds.sort(key=lambda c: c["conditionResult"], reverse=True)   # ints, by _shape_error
    quoted = ", ".join(f"{_PRIORITY.get(c['conditionResult'], c['conditionResult'])} "
                       f"{_OPS.get(c.get('type'), c.get('type'))} {c.get('comparison')}" for c in conds) or "no condition"
    return manual(f"percent change against {shift} earlier, Sentry conditions {quoted}: whether `comparison` is the "
                   "change in percent or Sentry's 100±X form is unconfirmed (seanpeterkin/dart#14 Q1); change "
                   "expression kept, no rule created", expr)
