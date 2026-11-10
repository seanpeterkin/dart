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
from ...core.terraform import CHANNEL_FREQUENCY_MINUTES
from .actions import ROUTES_FAITHFULLY, as_id, resolve_action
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


def item_name(item, kind):
    """(name, notes): a missing name is shown with the id, and said so."""
    name = item.get("name")
    if isinstance(name, str) and name.strip():
        return name, []
    return f"Sentry {kind} {item.get('id')}", ["name missing from export"]


def query_obj(det):
    sources = det.get("dataSources")
    first = sources[0] if isinstance(sources, list) and sources and isinstance(sources[0], dict) else {}
    q = first.get("queryObj")
    return q if isinstance(q, dict) else {}


def enabled_note(enabled):
    """(status, note or None) for a detector's `enabled`: a disabled one says so; an absent or non-boolean
    one is created disabled, approximated, saying which (as workflows' _disabled does)."""
    if enabled is False:
        return TRANSLATED, "disabled in Sentry"
    if enabled is None:
        return APPROXIMATED, "enabled state missing from export; created disabled"
    if enabled is not True:
        return APPROXIMATED, f"enabled value {enabled!r} is not a boolean; created disabled"
    return TRANSLATED, None


def _entry(det, name, type_, query, status, notes):
    return {"name": name, "id": det.get("id"), "type": type_, "query": query, "status": status, "notes": notes,
            "promql": None}


def convert_detector(det, ctx: Ctx) -> Tuple[str, Asset]:
    """-> (result kind, Asset). Never raises on detector content; every detector gets an entry."""
    t = det.get("type")
    if t == METRIC:
        return CHECK_RULES, _metric(det, ctx)
    if t == UPTIME:
        from .uptime import convert_uptime   # uptime.py imports this module's helpers
        return SYNTHETIC_CHECKS, convert_uptime(det, ctx)
    name, notes = item_name(det, "detector")
    sid = str(det.get("id", ""))
    if t == CRON:
        cfg = query_obj(det).get("config")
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


# ------------------------------------------------------------------ workflows (alerts) and their actions
ROUTING, ISSUE = "routing", "issue"
_ROUTABLE = (METRIC, UPTIME, CRON)
NO_ALERT = "no Sentry alert connected, so no notification channel"
_SENTRY_DEFAULT_FREQUENCY = 30   # Workflow.DEFAULT_FREQUENCY: what Sentry uses when config.frequency is not set
_WORKFLOW_SHAPE = (
    (("id",), (str, int)), (("config",), _OBJECT), (("config", "frequency"), _INTEGER),
    (("environment",), _STRING), (("detectorIds",), _LIST), (("triggers",), _OBJECT),
    (("triggers", "conditions"), _LIST), (("actionFilters",), _LIST),
)


@dataclass(frozen=True)
class Alerts:
    """The workflows, the people their actions name, and the detector <-> workflow links read both ways
    (a link may be listed on either side)."""
    workflows: dict              # workflow id -> workflow
    detectors: dict              # detector id -> detector
    members: Optional[list]      # members.json; None = not exported
    teams: Optional[list]        # teams.json; None = not exported
    det_workflows: dict          # detector id -> workflow ids, sorted
    wf_detectors: dict           # workflow id -> detector ids, sorted


def _ids(v):
    """A list of string or integer ids as strings; None when absent or malformed (said by the shape notes)."""
    ids = [as_id(i) for i in v] if isinstance(v, list) else None
    return ids if ids is not None and all(ids) else None


def alerts(detectors, workflows, members, teams) -> Alerts:
    from . import _id_key   # the package's id order ("9" before "10")
    dets = {as_id(d.get("id")): d for d in detectors if as_id(d.get("id"))}
    wfs = {as_id(w.get("id")): w for w in workflows if as_id(w.get("id"))}
    det_wf = {d: set(_ids(det.get("workflowIds")) or []) for d, det in dets.items()}
    wf_det = {w: set(_ids(wf.get("detectorIds")) or []) for w, wf in wfs.items()}
    for w, ds in list(wf_det.items()):
        for d in ds:
            det_wf.setdefault(d, set()).add(w)
    for d, ws in list(det_wf.items()):
        for w in ws:
            wf_det.setdefault(w, set()).add(d)
    return Alerts(wfs, dets, members, teams, {k: sorted(v, key=_id_key) for k, v in det_wf.items()},
                  {k: sorted(v, key=_id_key) for k, v in wf_det.items()})


def _workflow_shape_error(wf):
    """The first workflow field the linking reads that has a type it cannot use, or a note on a field whose
    absence has no safe reading; None when the workflow can be read."""
    for path, kinds in _WORKFLOW_SHAPE:
        note = _wrong(_dotted(path), _at(wf, path), kinds)
        if note:
            return note
    if as_id(wf.get("id")) is None:
        return "id missing from export"
    if "triggers" not in wf:   # null is a workflow without trigger conditions; a missing key is unknown
        return "triggers missing from export"
    if _ids(wf.get("detectorIds")) is None:
        return "detectorIds missing from export" if wf.get("detectorIds") is None else \
            f"`detectorIds` must list ids, got {wf['detectorIds']!r}"
    conds = _at(wf, ("triggers", "conditions")) or []
    filters = wf.get("actionFilters") or []
    groups = [("triggers.conditions", conds)] + [
        (f"actionFilters[{i}].{k}", f.get(k) if isinstance(f, dict) else None)
        for i, f in enumerate(filters) for k in ("conditions", "actions")]
    for i, f in enumerate(filters):
        if not isinstance(f, dict):
            return f"`actionFilters[{i}]` is {type(f).__name__}, expected an object"
    for where, items in groups:
        if items is not None and not isinstance(items, list):
            return f"`{where}` is {type(items).__name__}, expected a list"
        if where.endswith("conditions") and not all(isinstance(c, dict) and isinstance(c.get("type"), str)
                                                    for c in items or []):
            return f"`{where}` must list objects with a string `type`"
    return None


def _trigger_types(wf):
    """The workflow's trigger condition types (shape checked by _workflow_shape_error; null = none)."""
    return [c["type"] for c in _at(wf, ("triggers", "conditions")) or []]


def workflow_role(wf, al: Alerts) -> str:
    """The only decider of a workflow's role (F8). ROUTING: it reads cleanly, it links at least one detector,
    every linked detector is in the export and is a metric, uptime or cron monitor, and it has no trigger
    conditions; it gets no entry of its own and its actions become channels on those detectors. Anything
    else is ISSUE: a manual entry of its own, with its channels still resolved."""
    if _workflow_shape_error(wf):
        return ISSUE
    linked = al.wf_detectors.get(as_id(wf["id"])) or []
    if not linked or any(d not in al.detectors or al.detectors[d].get("type") not in _ROUTABLE for d in linked):
        return ISSUE
    return ISSUE if _trigger_types(wf) else ROUTING


@dataclass
class _Routed:
    channels: list
    actions: list   # report entries {workflow, type, target, status, note}
    notes: list
    status: str


def _route(wf, al: Alerts) -> _Routed:
    """Every action of a readable workflow resolved, plus the notes on what Dash0 cannot keep of its
    filters, frequency and environment. Disabled or not, it is the caller that decides about channels."""
    wid = as_id(wf["id"])
    out = _Routed([], [], [], TRANSLATED)

    def caveat(note):
        out.notes.append(f"workflow {wid}: {note}")
        out.status = worse(out.status, APPROXIMATED)

    for f in wf.get("actionFilters") or []:
        for cond in f.get("conditions") or []:
            t, cmp_ = cond["type"], cond.get("comparison")
            if t == "issue_priority_greater_or_equal":
                caveat(f"notifies only at Sentry priority {_PRIORITY.get(cmp_, repr(cmp_))} or higher; Dash0 "
                       "notifies at every alert state")
            else:
                caveat(f"action filter `{t}` ({cmp_!r}) not carried over; Dash0 notifies at every alert state")
        for action in f.get("actions") or []:
            o = resolve_action(action, al.members, al.teams)
            out.channels.extend(o.channels)
            out.actions.append({"workflow": wid, "type": action.get("type") if isinstance(action, dict) else None,
                                "target": o.target, "status": o.status, "note": o.note})
            if o.note:
                out.notes.append(f"workflow {wid}: {o.note}")
            if o.status not in ROUTES_FAITHFULLY:
                out.status = worse(out.status, APPROXIMATED)
    if not out.actions:
        out.notes.append(f"workflow {wid}: no actions")
    freq = _at(wf, ("config", "frequency"))
    if freq is None:
        caveat(f"frequency not set (Sentry default {_SENTRY_DEFAULT_FREQUENCY} minutes); Dash0 channels repeat "
               f"every {CHANNEL_FREQUENCY_MINUTES} minutes")
    elif freq != CHANNEL_FREQUENCY_MINUTES:
        caveat(f"notifies at most every {freq} minutes; Dash0 channels repeat every "
               f"{CHANNEL_FREQUENCY_MINUTES} minutes")
    if wf.get("environment"):
        caveat(f"limited to environment `{wf['environment']}`; the Dash0 channels are not")
    return out


def _channels(channels):
    """De-duplicated by id and sorted by id, so the same channel from two workflows is one channel."""
    return [c for _, c in sorted({c["id"]: c for c in channels}.items())]


def link_alerts(asset: Asset, det, al: Alerts) -> None:
    """Give a detector's entry the channels of the enabled workflows linked to it, and a note for every
    action, filter or link Dash0 cannot keep. A link to a workflow missing from the export is said so,
    which is a different note from a detector no workflow names."""
    entry = asset.report
    did = as_id(det.get("id"))
    notes, status, channels, actions = [], TRANSLATED, [], []
    raw = det.get("workflowIds")
    if raw is None:
        notes.append("workflowIds missing from export; linked only through the workflows that list this detector")
        status = APPROXIMATED
    elif _ids(raw) is None:
        notes.append(f"`workflowIds` must list ids, got {raw!r}; linked only through the workflows that list "
                     "this detector")
        status = APPROXIMATED
    wids = (al.det_workflows.get(did) if did else _ids(raw)) or []   # a detector without an id: its own list
    if not wids:
        notes.append(NO_ALERT)
    for wid in wids:
        wf = al.workflows.get(wid)
        problem = _workflow_shape_error(wf) if wf is not None else None
        if wf is None or problem:
            notes.append(f"workflow {wid} not in export" if wf is None else
                         f"workflow {wid} cannot be read ({problem}); no channel from it")
            status = APPROXIMATED
            continue
        if wf.get("enabled") is not True:
            notes.append(f"workflow {wid} {_disabled(wf)}; no channel from it")
            status = status if wf.get("enabled") is False else APPROXIMATED
            continue
        r = _route(wf, al)
        channels += r.channels
        actions += r.actions
        notes += r.notes
        status = worse(status, r.status)
        if _trigger_types(wf):
            notes.append(f"workflow {wid} also requires trigger {', '.join(_trigger_types(wf))}; not carried over")
            status = APPROXIMATED
    asset.channels = _channels(channels)
    entry["actions"] = actions
    entry["notes"].extend(dict.fromkeys(notes))
    entry["status"] = worse(entry["status"], status)


def workflow_entry(wf, al: Alerts) -> Asset:
    """An ISSUE workflow (see workflow_role): a manual entry saying why, with its actions resolved."""
    name, notes = item_name(wf, "workflow")
    entry = _entry(wf, name, "workflow", "", MANUAL, notes)
    asset = Asset(name=name, source_id=str(wf.get("id", "")), report=entry)
    problem = _workflow_shape_error(wf)
    if problem:
        entry["notes"].append(f"{problem}; its actions are not resolved")
        entry["actions"] = []
        return asset
    wid = as_id(wf["id"])
    triggers = _trigger_types(wf)
    if triggers:
        entry["notes"].append(f"Sentry issue alert (trigger {', '.join(triggers)}) has no Dash0 equivalent; "
                              "recreate it by hand or keep it in Sentry")
    linked = al.wf_detectors.get(wid) or []
    if not linked:
        entry["notes"].append("no monitor (detector) connected")
    for d in linked:
        if d not in al.detectors:
            entry["notes"].append(f"detector {d} not in export")
        elif al.detectors[d].get("type") not in _ROUTABLE:
            entry["notes"].append(f"connected to detector {d} of type `{al.detectors[d].get('type')}`")
    r = _route(wf, al)
    entry["notes"].extend(dict.fromkeys(r.notes))
    entry["actions"] = r.actions
    if wf.get("enabled") is True:
        asset.channels = _channels(r.channels)
    else:
        entry["notes"].append(f"alert {_disabled(wf)}; no channel created")
    return asset


def _disabled(wf):
    """Why a workflow contributes no channel: disabled in Sentry, or its enabled state is unknown."""
    enabled = wf.get("enabled")
    if enabled is False:
        return "is disabled in Sentry"
    return "enabled state missing from export" if enabled is None else f"enabled state {enabled!r} not a boolean"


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
    name, notes = item_name(det, "detector")
    config = det.get("config") if isinstance(det.get("config"), dict) else {}
    detection = config.get("detectionType")
    type_ = f"{METRIC}/{detection}" if isinstance(detection, str) and detection else METRIC
    sq = query_obj(det).get("snubaQuery")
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
    if detection is None:
        return manual("detectionType missing from export", base.expr)
    if detection not in ("static", "percent"):
        return manual(f"detection type `{detection}` not supported", base.expr)
    percent = detection == "percent"
    delta = config.get("comparisonDelta")
    if percent and not _positive_int(delta):
        what = "missing from export" if delta is None else f"{delta!r} is not a positive number of seconds"
        return manual(f"percent-change detector: comparisonDelta {what}; no rule created", base.expr)

    try:   # percent thresholds are percentages of the earlier value, never durations
        levels = _levels(det.get("conditionGroup"), None if percent else base.unit)
    except _Refused as e:
        return manual(str(e), base.expr)
    op, critical, degraded, level_notes, level_status = levels
    try:
        if percent:
            expr = _percent_expr(t.query, w, base.expr, assets.duration(delta))
        else:
            expr = build(t.query, w, fill_zero=op in _BELOW and t.query.fn in _FILL_FNS).expr
    except ValueError as e:
        return manual(f"query not expressible in PromQL: {e}", base.expr)
    entry["status"] = worse(entry["status"], level_status)
    if percent:
        entry["notes"].append(f"percent change against {assets.duration(delta)} earlier: like Sentry, the rule "
                              "compares current / earlier × 100 with the threshold (140 = 40% higher, 60 = 40% "
                              "lower) and skips windows whose earlier value is 0")
    entry["notes"].extend(level_notes)
    enabled = det.get("enabled")
    level, note = enabled_note(enabled)
    entry["status"] = worse(entry["status"], level)
    if note:
        entry["notes"].append(note)
    entry["promql"] = with_threshold(expr, _OPS[op])
    description = det.get("description")
    description = description if isinstance(description, str) and description.strip() else name
    doc, adjustments = assets.check_rule(
        ctx.source, name, name, entry["promql"], summary=name, description=description,
        critical=critical, degraded=degraded, source_id=det.get("id", ""), enabled=enabled is True,
        approximation_notes=list(entry["notes"]) if entry["status"] == APPROXIMATED else None)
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


def _percent_expr(query, w, base_expr, shift):
    """Sentry's percent detectors compare current / earlier * 100 with the threshold as stored (100 ± X,
    getsentry/sentry incidents/utils/process_update_helpers.py) and skip an update whose earlier value is 0;
    `> 0` drops those windows here too, instead of dividing by zero."""
    prev = build(query, w, offset=shift).expr
    return f"100 * ({base_expr}) / (({prev}) > 0)"
