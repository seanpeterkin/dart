"""Sentry aggregates, filter keys and group-by columns mapped to neutral EventQuery parts.

Every mapping returns a status and notes. Anything not in the tables is manual: an unknown aggregate
is never counted, and an unknown error-event field is never guessed.
"""
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

from ...core.eventquery import SPAN_STATUS_KEY, Filter
from ...core.logs import BODY, SEVERITY
from .options import SERVICE_KEY, SentryOptions, project_filter, resolve_project
from .search import Term

TRANSLATED, APPROXIMATED, MANUAL = "translated", "approximated", "manual"

KIND_KEY = "otel.span.kind"
SERVER = Filter(KIND_KEY, "is", ("SERVER",))
ERROR_STATUS = Filter(SPAN_STATUS_KEY, "is", ("ERROR",))
SEGMENT_NOTE = "Sentry transactions (segment spans) approximated as SERVER spans"
_FAILURE = "Sentry failure = span status other than ok/cancelled/unknown"


@dataclass(frozen=True)
class Ctx:
    """What a mapping needs to know about the query it belongs to."""
    signal: str                      # EventQuery signal
    errors: bool = False             # the Sentry errors dataset (span events in Dash0)
    segment: bool = False            # transactions dataset, or the query has is_transaction:true
    opts: SentryOptions = SentryOptions()
    projects: Optional[list] = None  # projects.json; None = not exported


@dataclass
class Mapped:
    """filters (or fn spec) is None <=> status == "manual"."""
    status: str
    notes: List[str]
    filters: Optional[Tuple[Filter, ...]] = None
    fn: Optional[dict] = None        # map_aggregate: EventQuery kwargs (fn, field, q, per)
    key: Optional[str] = None        # map_column: OTel group-by key


def _manual(note):
    return Mapped(MANUAL, [note])


# ------------------------------------------------------------------ aggregates
_AGG = re.compile(r"^([a-z_0-9]+)\((.*)\)$")
_PCT = {"p50": 0.5, "p75": 0.75, "p90": 0.9, "p95": 0.95, "p99": 0.99}
_RATE = {"epm": 60, "spm": 60, "eps": 1, "sps": 1}
_DURATIONS = ("span.duration", "transaction.duration")


def map_aggregate(aggregate, ctx: Ctx) -> Mapped:
    """`p95(span.duration)` etc. -> EventQuery kwargs plus filters the aggregate implies."""
    m = _AGG.match((aggregate or "").strip())
    if not m:
        return _manual(f"aggregate `{aggregate}` not supported")
    name, arg = m.group(1), m.group(2).strip()
    args = [a.strip() for a in arg.split(",")] if arg else []
    notes, status, implied = [], TRANSLATED, []

    if name in _RATE and not args:
        return Mapped(TRANSLATED, [], (), {"fn": "rate", "per": _RATE[name]})
    if name == "count" and (not args or (args == ["span.duration"] and ctx.signal == "spans")):
        return Mapped(TRANSLATED, [], (), {"fn": "count"})
    if ctx.signal != "spans":
        return _manual(f"aggregate `{aggregate}` not supported on Sentry {'errors' if ctx.errors else ctx.signal}")
    if name == "failure_rate" and not args:
        return Mapped(APPROXIMATED, [f"{_FAILURE}; Dash0 error ratio = span status ERROR"], (), {"fn": "error_ratio"})
    if name == "failure_count" and not args:
        return Mapped(APPROXIMATED, [f"{_FAILURE}; counted as Dash0 spans with status ERROR"],
                      (ERROR_STATUS,), {"fn": "count"})

    if name in ("avg", "sum", "max", "min", "percentile") or name in _PCT or name == "p100":
        if not args or args[0] not in _DURATIONS:
            return _manual(f"aggregate `{aggregate}` not supported (only span duration has a Dash0 histogram)")
        if args[0] == "transaction.duration":
            implied.append(SERVER)
            notes.append(SEGMENT_NOTE)
            status = APPROXIMATED
        if name in ("avg", "sum") and len(args) == 1:
            fn = {"fn": name, "field": "duration"}
        elif name in _PCT and len(args) == 1:
            fn = {"fn": "quantile", "field": "duration", "q": _PCT[name]}
        elif name in ("p100", "max") and len(args) == 1:
            fn = {"fn": "quantile", "field": "duration", "q": 1.0}
            notes.append(f"`{aggregate}` approximated with histogram_quantile(1) (bucket upper bound)")
            status = APPROXIMATED
        elif name == "percentile" and len(args) == 2:
            try:
                q = float(args[1])
            except ValueError:
                return _manual(f"aggregate `{aggregate}`: percentile `{args[1]}` is not a number")
            if not 0 < q <= 1:
                return _manual(f"aggregate `{aggregate}`: percentile must be in (0, 1]")
            fn = {"fn": "quantile", "field": "duration", "q": q}
        else:
            # min: histogram_quantile(0) is the lowest bucket bound, not the fastest span
            return _manual(f"aggregate `{aggregate}` not supported")
        return Mapped(status, notes, tuple(implied), fn)
    return _manual(f"aggregate `{aggregate}` not supported")


# ------------------------------------------------------------------ filter keys
_SIMPLE = {  # Sentry key -> (OTel key, status, note)
    "environment": ("deployment.environment.name", TRANSLATED, None),
    "release": ("service.version", APPROXIMATED,
                "Sentry `release` mapped to service.version (release `pkg@1.2.3` vs version; backfill unverified)"),
    "http.status_code": ("http.response.status_code", TRANSLATED, None),
    "http.response_status_code": ("http.response.status_code", TRANSLATED, None),
    "http.method": ("http.request.method", TRANSLATED, None),
    "http.request.method": ("http.request.method", TRANSLATED, None),
    "span.name": ("dash0.operation.name", APPROXIMATED, "Sentry `span.name` mapped to dash0.operation.name"),
    "span.system": ("db.system.name", APPROXIMATED, "Sentry `span.system` mapped to db.system.name"),
    "db.system": ("db.system.name", APPROXIMATED, "Sentry `db.system` mapped to db.system.name"),
}
_SPAN_ONLY = ("span.", "transaction", "is_transaction")
_SPAN_OPS = {
    "http.server": (SERVER, Filter("http.request.method", "exists")),
    "http.client": (Filter(KIND_KEY, "is", ("CLIENT",)), Filter("http.request.method", "exists")),
    "db": (Filter("db.system.name", "exists"),),
}
_NO_EQUIVALENT = ("span.description", "span.id", "message", "error.value", "level", "user", "trace")
# Sentry-owned attributes: Dash0 has no label of that name, and a negation on a missing label matches everything
_MAPPED_SPAN_KEYS = ("span.kind", "span.status", "span.op", "span.name", "span.system")
_SENTRY_KEYS = ("platform", "os", "browser", "device", "geo", "sdk")
_SENTRY_PREFIXES = ("transaction.", "measurements.", "timestamp", "sdk.", "platform.")
# Labels Dash0 documents on span metrics (research doc section 8): a negation on them is faithful
_DOCUMENTED_SPAN_LABELS = ("http.route", "http.response.status_code", "service.name", "dash0.operation.name",
                           "dash0.operation.type")
# service.name is a resource attribute on dash0.logs too, so a negation on it is faithful for logs as well
_DOCUMENTED_LOG_LABELS = ("service.name",)
_DURATION_SIZE_KEY = re.compile(r"(duration|self_time|size|length|bytes)$")
_UNIT_VALUE = re.compile(r"^\d+(\.\d+)?(ms|s|m|min|h|hr|d|day|w|wk|b|kb|mb|gb|tb|kib|mib|gib|tib|bytes)$", re.I)
# Sentry log severity is free text; known spellings -> Dash0 severity range
_SEVERITY = {"trace": "TRACE", "debug": "DEBUG", "info": "INFO", "information": "INFO", "warn": "WARN",
             "warning": "WARN", "err": "ERROR", "error": "ERROR", "fatal": "FATAL", "critical": "FATAL"}
# Sentry span statuses counted as failures; ok, cancelled and unknown are not
_SPAN_STATUS_ERRORS = ("internal_error", "invalid_argument", "deadline_exceeded", "not_found", "already_exists",
                       "permission_denied", "resource_exhausted", "failed_precondition", "aborted", "out_of_range",
                       "unimplemented", "unavailable", "data_loss", "unauthenticated")


def environment_filter(env) -> Tuple[Filter, Optional[str]]:
    """A detector's `environment` (or a dashboard's list of them) as the filter (and note) an
    `environment:<env>` search term gives."""
    otel, _, note = _SIMPLE["environment"]
    return Filter(otel, "is", (env,) if isinstance(env, str) else tuple(env)), note


def _no_equivalent(key):
    return (key in _NO_EQUIVALENT or key.startswith(("user.", "trace.", "sentry.")) or "[" in key)


def _sentry_owned(key):
    return (key in _SENTRY_KEYS or key.startswith(_SENTRY_PREFIXES)
            or (key.startswith("span.") and key not in _MAPPED_SPAN_KEYS))


def _project(term, ctx):
    if term.op not in ("is", "is_not"):
        return _manual(f"`{term.key}` with `{term.op}` not supported")
    slugs = list(term.values)
    if term.key == "project.id":
        slugs = []
        for v in term.values:
            slug, err = resolve_project(v, ctx.projects)
            if err:
                return _manual(err)
            slugs.append(slug)
    if any("*" in s for s in slugs) and ctx.opts.project_map is not None:
        return _manual(f"project wildcard `{','.join(slugs)}` cannot be resolved through --project-map")
    f, note = project_filter(slugs, ctx.opts, term.op)
    return Mapped(APPROXIMATED, [note], (f,))


def _simple(key, otel, term, status, note, upper=False):
    if term.op in ("exists", "not_exists"):
        f = Filter(otel, term.op)
    else:
        f = Filter(otel, term.op, tuple(v.upper() for v in term.values) if upper else term.values)
    return Mapped(status, [note] if note else [], (f,))


def map_term(term, ctx: Ctx) -> Mapped:
    """One parsed search term -> Dash0 filters."""
    key, logs = term.key, ctx.signal == "logs"
    if term.op == "text" or (key == "message" and logs):
        if not logs:
            return _manual(f"free text / message search `{term.values[0]}` has no Dash0 metric attribute "
                           "on spans or error events")
        if term.op in ("exists", "not_exists") or len(term.values) != 1:
            return _manual(f"`message` with `{term.op}` or a value list is not supported")
        op = "is" if term.op == "text" else term.op
        return Mapped(APPROXIMATED, [f'full-text search "{term.values[0]}" kept as a body `contains` filter'],
                      (Filter(BODY, op, term.values),))
    if key in ("project", "project.id"):
        return _project(term, ctx)
    if _no_equivalent(key):
        return _manual(f"Sentry field `{key}` has no Dash0 equivalent")
    if _sentry_owned(key):
        return _manual(f"Sentry field `{key}` is Sentry-owned; Dash0 has no such attribute")
    if (logs or ctx.errors) and key.startswith(_SPAN_ONLY):
        return _manual(f"span field `{key}` does not apply to Sentry {'errors' if ctx.errors else 'logs'}")
    if key in _SIMPLE:
        return _simple(key, _SIMPLE[key][0], term, *_SIMPLE[key][1:])
    if key == "severity" and logs:
        if term.op in ("exists", "not_exists"):
            return _simple(key, SEVERITY, term, TRANSLATED, None)
        levels = [_SEVERITY.get(v.lower()) for v in term.values]
        if None in levels:
            return _manual(f"Sentry log severity `{','.join(term.values)}` has no known Dash0 severity range")
        levels = tuple(dict.fromkeys(levels))
        return Mapped(APPROXIMATED, [f"Sentry log severity `{','.join(term.values)}` (free text) mapped to "
                                     f"Dash0 severity range {','.join(levels)}"],
                      (Filter(SEVERITY, term.op, levels),))
    if key == "span.kind":
        return _simple(key, KIND_KEY, term, TRANSLATED, None, upper=True)
    if key == "error.type" and ctx.errors:
        return _simple(key, "exception.type", term, APPROXIMATED,
                       "Sentry `error.type` mapped to the span event attribute exception.type")
    plain = term.op in ("is", "is_not") and not any("*" in v for v in term.values)
    if key == "span.status":
        if not plain:
            return _manual(f"`{key}` with `{term.op}` or a wildcard is not supported")
        unknown = [v for v in term.values if v != "ok" and v not in _SPAN_STATUS_ERRORS]
        if unknown:
            return _manual(f"Sentry span.status `{','.join(unknown)}` has no OTel status code equivalent")
        codes = tuple(dict.fromkeys(c for v in term.values for c in (("OK", "UNSET") if v == "ok" else ("ERROR",))))
        return Mapped(APPROXIMATED, [f"Sentry span.status `ok` = OTel OK or UNSET; {_FAILURE}, mapped to OTel ERROR"],
                      (Filter(SPAN_STATUS_KEY, term.op, codes),))
    if key == "span.op":
        if not plain or len(term.values) != 1 or term.values[0] not in _SPAN_OPS:
            return _manual(f"Sentry `span.op` `{','.join(term.values) or term.op}` has no Dash0 equivalent")
        fs = _SPAN_OPS[term.values[0]]
        if term.op == "is_not":
            if len(fs) != 1:
                return _manual(f"negated `span.op:{term.values[0]}` is not expressible as attribute filters")
            fs = (Filter(fs[0].key, "not_exists"),)
        return Mapped(APPROXIMATED, [f"Sentry span.op `{term.values[0]}` inferred from OTel span kind and attributes"],
                      fs)
    if key == "is_transaction":
        if not plain or len(term.values) != 1 or term.values[0].lower() not in ("true", "false", "1", "0"):
            return _manual(f"`is_transaction` value `{','.join(term.values)}` not supported")
        positive = (term.values[0].lower() in ("true", "1")) == (term.op == "is")
        return Mapped(APPROXIMATED, [SEGMENT_NOTE],
                      (SERVER if positive else Filter(KIND_KEY, "is_not", ("SERVER",)),))
    if key == "transaction":
        if not ctx.segment:
            return _manual("`transaction` filters segment (root) span names; Dash0 has no segment name on child spans "
                           "(add is_transaction:true to scope it to SERVER spans)")
        if term.op not in ("is", "is_not"):
            return _manual(f"`transaction` with `{term.op}` not supported")
        return Mapped(APPROXIMATED, ["Sentry `transaction` mapped to dash0.operation.name of SERVER spans"],
                      (Filter("dash0.operation.name", term.op, term.values), SERVER))
    if ctx.errors:
        return _manual(f"Sentry error field `{key}` has no known Dash0 span event attribute")
    otel = key[len("resource."):] if key.startswith("resource.") else key
    documented = otel in (_DOCUMENTED_SPAN_LABELS if ctx.signal == "spans" else
                          _DOCUMENTED_LOG_LABELS if ctx.signal == "logs" else ())
    if term.op in ("is_not", "not_exists") and not documented:
        return _manual(f"negated filter on unmapped `{key}`: the attribute may not exist in Dash0, "
                       "and a negation on a missing label matches everything")
    if _DURATION_SIZE_KEY.search(key) and any(_UNIT_VALUE.match(v) for v in term.values):
        return _manual(f"`{key}:{','.join(term.values)}` is a Sentry duration/size value; units differ in Dash0")
    if documented:
        return _simple(key, otel, term, APPROXIMATED,
                       f"`{key}` mapped to `{otel}`, a label Dash0 documents on {ctx.signal} metrics")
    return _simple(key, otel, term, APPROXIMATED, f"`{key}` assumed to be the attribute `{otel}` in Dash0")


# ------------------------------------------------------------------ group-by columns
def map_column(column, ctx: Ctx) -> Mapped:
    """A group-by column -> one OTel key. Columns whose values differ in Dash0 are approximated."""
    if "(" in column:
        return _manual(f"column `{column}` is an aggregate or function, not a group-by attribute")
    if column in ("project", "project.id"):
        return Mapped(APPROXIMATED, ["grouped by service.name in place of Sentry project"], key=SERVICE_KEY)
    if column in ("span.op", "transaction", "is_transaction") or _no_equivalent(column):
        return _manual(f"group-by `{column}` has no Dash0 equivalent")
    if column == "severity" and ctx.signal == "logs":
        return Mapped(APPROXIMATED, ["grouped by Dash0 severity range, not Sentry's free-text severity"],
                      key=SEVERITY)
    if column == "span.status" and ctx.signal == "spans":
        return Mapped(APPROXIMATED, ["grouped by OTel span status code (OK/UNSET/ERROR), not Sentry span.status"],
                      key=SPAN_STATUS_KEY)
    m = map_term(Term(column, "exists", ()), ctx)
    if m.status == MANUAL or not m.filters or len(m.filters) != 1:
        return _manual(f"group-by `{column}` has no Dash0 equivalent")
    return Mapped(m.status, m.notes, key=m.filters[0].key)
