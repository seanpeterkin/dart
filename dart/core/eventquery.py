"""Vendor-neutral event queries (spans, span events, logs) and their PromQL on Dash0's built-in metrics.

A source parses its own query language into an EventQuery: a signal, an aggregation, attribute
filters and group-by keys, all in OTel attribute names. `build` turns it into PromQL. Every source
gets the same metric names, label names and expression shapes, so they are stated here only.

Filter values may contain `*` wildcards. `?` is a literal character (unlike `core.logs` terms).
`build` raises ValueError for a combination it cannot express; it never returns a placeholder.
"""
from dataclasses import dataclass
from typing import Optional, Tuple

from .logs import BODY, promql_matchers
from .promql import anchored, quote, to_label, wildcard_regex

SIGNALS = ("spans", "span_events", "logs")
FNS = ("count", "rate", "avg", "sum", "quantile", "error_ratio")
SPAN_COUNT_METRIC = "dash0.spans"         # equal to datadog ddquery._translate_apm hits/errors
SPAN_LATENCY_METRIC = "dash0.spans.red"   # SERVER spans, before sampling, fixed labels (Datadog trace.* latency)
SPAN_DURATION_METRIC = "dash0.spans.duration"   # every span kind, any attribute, after sampling
SPAN_EVENT_METRIC = "dash0.span.events"
LOG_METRIC = "dash0.logs"
_COUNT_METRIC = {"spans": SPAN_COUNT_METRIC, "span_events": SPAN_EVENT_METRIC, "logs": LOG_METRIC}
SPAN_STATUS_KEY = "otel.span.status.code"
_DURATION_FNS = ("avg", "sum", "quantile")
_RATE_UNIT = {1: "per_second", 60: "per_minute"}


@dataclass(frozen=True)
class Filter:
    key: str                       # OTel attribute key (dotted); core.logs.BODY allowed for logs
    op: str                        # "is" | "is_not" | "exists" | "not_exists"
    values: Tuple[str, ...] = ()   # `*` = wildcard; empty for exists / not_exists


@dataclass(frozen=True)
class EventQuery:
    signal: str                    # one of SIGNALS
    fn: str                        # one of FNS
    field: Optional[str] = None    # only "duration" (spans) for avg / sum / quantile
    q: Optional[float] = None      # quantile in (0, 1]
    per: int = 1                   # rate scale: 1 = per second, 60 = per minute
    filters: Tuple[Filter, ...] = ()
    group_by: Tuple[str, ...] = ()  # OTel attribute keys, order kept


@dataclass(frozen=True)
class Built:
    expr: str
    groups: Tuple[str, ...]        # PromQL label names
    unit: str                      # "count" | "per_second" | "per_minute" | "seconds" | "ratio"


def _literal_q_regex(value):
    """Like wildcard_regex, but `?` stays a literal character."""
    return "\\?".join(wildcard_regex(part) for part in value.split("?"))


def _matchers(f, signal):
    lab = to_label(f.key)
    if f.op in ("exists", "not_exists"):
        if f.values:
            raise ValueError(f"`{f.op}` filter on {f.key} takes no values")
        return [f'{lab}{"!=" if f.op == "exists" else "="}""']
    if f.op not in ("is", "is_not"):
        raise ValueError(f"unknown filter op {f.op!r}")
    if not f.values:
        raise ValueError(f"`{f.op}` filter on {f.key} needs at least one value")
    neg = f.op == "is_not"
    if f.key == BODY:
        if signal != "logs":
            raise ValueError(f"{BODY} filters only apply to logs")
        if len(f.values) != 1:
            raise ValueError(f"{BODY} filter takes exactly one value")
    if not any("?" in v for v in f.values):
        return promql_matchers([(f.key, f.op, list(f.values))])
    if f.key == BODY:
        rx = "(?i).*" + _literal_q_regex(f.values[0]) + ".*"
    elif len(f.values) == 1 and "*" not in f.values[0]:
        return [f'{lab}{"!=" if neg else "="}{quote(f.values[0])}']
    else:
        rx = "|".join(_literal_q_regex(v) for v in f.values)
    return [f'{lab}{"!~" if neg else "=~"}{quote(anchored(rx))}']


def _selector(metric, filters, signal):
    parts = [f"otel_metric_name={quote(metric)}"] + [m for f in filters for m in _matchers(f, signal)]
    return "{" + ", ".join(parts) + "}"


def _validate(q):
    if q.signal not in SIGNALS:
        raise ValueError(f"unknown signal {q.signal!r}")
    if q.fn not in FNS:
        raise ValueError(f"unknown function {q.fn!r}")
    if q.fn in _DURATION_FNS:
        if q.field != "duration" or q.signal != "spans":
            raise ValueError(f"`{q.fn}` needs field 'duration' on spans (got {q.field!r} on {q.signal})")
    elif q.field is not None:
        raise ValueError(f"`{q.fn}` takes no field (got {q.field!r})")
    if q.fn == "quantile":
        if q.q is None or not 0 < q.q <= 1:
            raise ValueError(f"quantile needs q in (0, 1] (got {q.q!r})")
    elif q.q is not None:
        raise ValueError(f"`{q.fn}` takes no q")
    if q.fn == "rate" and q.per not in _RATE_UNIT:
        raise ValueError(f"rate per must be 1 or 60 (got {q.per!r})")
    if q.fn == "error_ratio" and q.signal != "spans":
        raise ValueError("error_ratio is only defined for spans")


def build(q: EventQuery, window: str, offset: str = "", fill_zero: bool = False,
          latency_metric: str = SPAN_LATENCY_METRIC) -> Built:
    """PromQL for `q` over `window` (e.g. "5m", "$__interval"), optionally shifted by `offset`.

    Duration functions read `latency_metric`: dash0.spans.red (SERVER spans, its fixed labels, counted
    before sampling) by default, or SPAN_DURATION_METRIC for queries over any span kind or attribute.

    Without events Dash0 has no series, where a source may show 0. `fill_zero=True` asks for that 0:
      * ungrouped count / rate: `((expr) or vector(0))`, wrapped whole because callers append
        ` <op> $__threshold` and a comparison binds tighter than `or`
      * error_ratio: `(errors or total * 0) / total`, so a group with traffic but no errors is 0;
        no traffic at all stays no data (0/0 is not a ratio)
      * grouped count / rate: ValueError. Groups that have no series cannot be listed, and
        inventing them would be a value from nothing.
      * duration functions: ValueError. No spans is not zero latency.
    Rules that fire "below N" on a count or ratio need it, or they never fire on silence; the caller
    decides. The default leaves absence as absence."""
    _validate(q)
    if fill_zero and (q.fn in _DURATION_FNS or (q.group_by and q.fn != "error_ratio")):
        raise ValueError(f"fill_zero is not possible for {'grouped ' if q.group_by else ''}{q.fn}")
    groups = tuple(to_label(g) for g in q.group_by)
    by = f" by ({', '.join(groups)})" if groups else ""
    shift = f" offset {offset}" if offset else ""

    def rng(metric, filters):
        return f"{_selector(metric, filters, q.signal)}[{window}]{shift}"

    if q.fn in _DURATION_FNS:
        r = rng(latency_metric, q.filters)
        if q.fn == "avg":
            return Built(f"histogram_avg(sum{by} (rate({r})))", groups, "seconds")
        if q.fn == "quantile":
            # .15g: `:g` rounds to 6 significant digits (0.9999999 -> 1)
            return Built(f"histogram_quantile({q.q:.15g}, sum{by} (rate({r})))", groups, "seconds")
        return Built(f"histogram_sum(sum{by} (increase({r})))", groups, "seconds")
    metric = _COUNT_METRIC[q.signal]
    if q.fn == "count":
        e, unit = f"sum{by} (increase({rng(metric, q.filters)}))", "count"
    elif q.fn == "rate":
        e = f"sum{by} (rate({rng(metric, q.filters)}))"
        e, unit = ("60 * " + e) if q.per == 60 else e, _RATE_UNIT[q.per]
    else:
        # error_ratio: the numerator is the denominator's set narrowed to ERROR spans
        errors = q.filters + (Filter(SPAN_STATUS_KEY, "is", ("ERROR",)),)
        num = f"sum{by} (increase({rng(metric, errors)}))"
        den = f"sum{by} (increase({rng(metric, q.filters)}))"
        return Built(f"({num} or {den} * 0) / {den}" if fill_zero else f"{num} / {den}", groups, "ratio")
    return Built(f"(({e}) or vector(0))" if fill_zero else e, groups, unit)


def series_name_format(groups) -> Optional[str]:
    """Perses legend for grouped series, e.g. "{{service_name}} · {{http_route}}"; None when ungrouped."""
    return " · ".join("{{" + g + "}}" for g in groups) if groups else None
