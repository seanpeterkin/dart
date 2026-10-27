"""A Sentry query (dataset, aggregate, search conditions, group-by columns) -> neutral EventQuery.

Detectors (snubaQuery) and dashboard widget queries both come through `translate`, so the signal
choice, the project mapping and the status rules are stated once.
"""
from dataclasses import dataclass
from typing import List, Optional, Sequence, Tuple

from ...core.eventquery import EventQuery, Filter
from .fields import APPROXIMATED, MANUAL, SEGMENT_NOTE, SERVER, TRANSLATED, Ctx, map_aggregate, map_column, map_term
from .options import SentryOptions
from .search import parse_search

# Decision (a) in seanpeterkin/dart#14: Sentry errors are Dash0 `exception` span events. Only here.
ERRORS_SIGNAL = "span_events"
_ERRORS_FILTER = Filter("otel.span.event.name", "is", ("exception",))
_ERRORS_NOTE = ("Sentry error events counted as OTel exception span events; exceptions recorded outside a span, "
                "or SDK-only errors, are missed")
_SEGMENT_DATASETS = ("transactions", "generic_metrics")
_WIDGET_SIGNALS = {"spans": "spans", "transaction-like": "spans", "logs": "logs", "error-events": ERRORS_SIGNAL}
_RANK = {TRANSLATED: 0, APPROXIMATED: 1, MANUAL: 2}
QUERY_MISSING = "query missing from export"


@dataclass
class Translation:
    query: Optional[EventQuery]   # invariant: query is None <=> status == "manual"
    status: str
    notes: List[str]


def worse(a, b) -> str:
    """The more severe of two statuses: manual > approximated > translated."""
    return a if _RANK[a] >= _RANK[b] else b


def signal_for(dataset, event_types, widget_type=None) -> Optional[str]:
    """The EventQuery signal for a Sentry dataset / widget type; None = not supported."""
    if widget_type is not None:
        return _WIDGET_SIGNALS.get(widget_type)
    types = sorted(event_types or [])
    if dataset == "events":
        return ERRORS_SIGNAL if types and set(types) <= {"error", "default"} else None
    if dataset == "events_analytics_platform":
        return {("trace_item_span",): "spans", ("trace_item_log",): "logs"}.get(tuple(types))
    if dataset in _SEGMENT_DATASETS:
        return "spans"
    return None


def _manual(notes):
    return Translation(None, MANUAL, list(dict.fromkeys(notes)))


def translate(dataset, event_types, aggregate, conditions, columns, opts: SentryOptions,
              extra_filters: Sequence[Tuple[Filter, Optional[str]]] = (), widget_type=None,
              projects=None) -> Translation:
    """`extra_filters` are (filter, note) pairs added after the query's own filters, e.g. a detector's
    project and environment; a note makes the result approximated. `projects` is projects.json
    (None = not exported), used for `project.id:` search terms."""
    signal = signal_for(dataset, event_types, widget_type)
    if signal is None:
        what = f"widget type `{widget_type}`" if widget_type is not None else \
            f"dataset `{dataset}` with event types {sorted(event_types or [])}"
        return _manual([f"Sentry {what} has no Dash0 equivalent"])
    if conditions is None:
        return _manual([QUERY_MISSING])
    parsed = parse_search(conditions)
    if parsed.terms is None:
        return _manual(parsed.notes)
    errors = signal == ERRORS_SIGNAL
    segment_dataset = dataset in _SEGMENT_DATASETS or widget_type == "transaction-like"
    segment = segment_dataset or any(t.key == "is_transaction" and t.op == "is" and t.values in (("true",), ("1",))
                                     for t in parsed.terms)
    ctx = Ctx(signal, errors=errors, segment=segment, opts=opts, projects=projects)

    status, notes, filters = TRANSLATED, [], []
    if errors:
        status, notes, filters = APPROXIMATED, [_ERRORS_NOTE], [_ERRORS_FILTER]
    if segment_dataset:
        status, notes, filters = APPROXIMATED, notes + [SEGMENT_NOTE], filters + [SERVER]
    agg = map_aggregate(aggregate, ctx)
    if agg.status == MANUAL:
        return _manual(notes + agg.notes)
    status, notes, filters = worse(status, agg.status), notes + agg.notes, filters + list(agg.filters)
    for term in parsed.terms:
        m = map_term(term, ctx)
        if m.status == MANUAL:
            return _manual(notes + m.notes)
        status, notes, filters = worse(status, m.status), notes + m.notes, filters + list(m.filters)
    group_by = []
    for col in columns or []:
        m = map_column(col, ctx)
        if m.status == MANUAL:
            return _manual(notes + m.notes)
        status, notes = worse(status, m.status), notes + m.notes
        group_by.append(m.key)
    for f, note in extra_filters:
        filters.append(f)
        if note:
            status, notes = worse(status, APPROXIMATED), notes + [note]
    query = EventQuery(signal, filters=tuple(dict.fromkeys(filters)), group_by=tuple(dict.fromkeys(group_by)),
                       **agg.fn)
    return Translation(query, status, list(dict.fromkeys(notes)))
