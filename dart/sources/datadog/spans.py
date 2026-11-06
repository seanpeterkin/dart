"""
Datadog span search (Trace Explorer syntax: `spans` dashboard queries, trace-analytics monitors) ->
core.eventquery filters, so spans get the same Dash0 PromQL every source uses: `dash0.spans` counts and
`dash0.spans.duration` latency (both cover every span kind and attribute, like a Datadog span search;
`dash0.spans.red` holds server operations only).

Fields map like APM tags (mapping.attr(..., "apm")): `service`, `env`, `resource_name`, `@http.status_code`
and any `@attribute`. `status:error|ok` is the span status, `span.kind` the span kind, and
`operation_name` goes through `apm_operations`. Full-text terms, numeric ranges and ORs across fields
have no span-metric equivalent and raise Untranslatable.
"""
import re

from ...core.eventquery import SPAN_COUNT_METRIC, SPAN_STATUS_KEY, EventQuery, Filter
from .ddquery import Untranslatable
from .logs import tokenize

KIND_KEY = "otel.span.kind"
_TV = re.compile(r"(?:@?[\w.\-]+:)?\$(\w+)(?:\.value)?")   # `env:$env` / `$env`: a dashboard variable
_NEG_TV = re.compile(r"(?:^|[\s(])(?:-|NOT\s+)(?:@?[\w.\-]+:)?\$\w+")
_OR_TV = re.compile(r"\bOR\s+(?:@?[\w.\-]+:)?\$\w+|(?:@?[\w.\-]+:)?\$\w+(?:\.value)?\s+OR\b")
SAMPLING_NOTE = ("Datadog span queries read indexed spans (its retention filters decide which); Dash0 counts "
                 "every span it receives, so counts can differ")
_QUANTILE = re.compile(r"^(?:pc|p)(\d+(?:\.\d+)?)$")


def _field_filter(field, op, vals, mapping):
    if field == "status":
        vals = [v.lower() for v in vals]
        if vals == ["error"]:
            return [Filter(SPAN_STATUS_KEY, op, ("ERROR",))]
        if vals == ["ok"]:
            return [Filter(SPAN_STATUS_KEY, "is" if op == "is_not" else "is_not", ("ERROR",))]
        raise Untranslatable(f"span status `{' OR '.join(vals)}` has no Dash0 equivalent (error or ok)")
    if field in ("span.kind", "span_kind"):
        return [Filter(KIND_KEY, op, tuple(v.upper() for v in vals))]
    if field == "operation_name":
        if op != "is" or len(vals) != 1:
            raise Untranslatable("a negated or OR-ed `operation_name` has no Dash0 span filter")
        spec = mapping.apm_operation_spec(vals[0])
        if spec is None:
            raise Untranslatable(f"operation `{vals[0]}` is not in the mapping's `apm_operations`; add it with a "
                                 "span `kind` and `filters` to select its spans")
        kind, filters = spec
        out = [Filter(KIND_KEY, "is", (kind,))] if kind else []
        for label, value in filters.items():
            if str(value).startswith("~"):
                raise Untranslatable(f"operation `{vals[0]}` uses a regex filter, which span queries cannot take")
            out.append(Filter(label, "is", (str(value),)))
        return out
    _, value_map = mapping.tag(field, "apm")
    return [Filter(mapping.attr(field, "apm"), op, tuple(value_map(v) for v in vals))]


def template_variables(q):
    """`$var` names in a span search; they become Dash0 filter variables (see with_variables)."""
    return [f"${v}" for v in dict.fromkeys(_TV.findall(q or ""))]


def with_variables(expr, variables):
    """Add `$var` matchers to every span selector of a built expression. Selectors are found by scanning,
    so a `}` inside a quoted value (`resource_name:"GET /users/{id}"`) is not mistaken for their end."""
    if not variables:
        return expr
    out, i = [], 0
    while True:
        j = expr.find(f'{{otel_metric_name="{SPAN_COUNT_METRIC}', i)   # dash0.spans, .duration, .red
        if j < 0:
            out.append(expr[i:])
            return "".join(out)
        k, quoted = j + 1, False
        while k < len(expr) and (quoted or expr[k] != "}"):
            if expr[k] == "\\" and quoted:
                k += 1
            elif expr[k] == '"':
                quoted = not quoted
            k += 1
        out.append(expr[i:k] + ", " + ", ".join(variables) + "}")
        i = k + 1


def parse_span_search(q, mapping):
    """Datadog span search -> tuple of eventquery Filters (ANDed); `$var` terms are left to with_variables."""
    if _NEG_TV.search(q or ""):
        raise Untranslatable("a negated template variable has no Dash0 equivalent (filter variables cannot be negated)")
    if _OR_TV.search(q or ""):
        raise Untranslatable("an OR with a template variable has no single Dash0 span filter")
    filters, pending_or = [], False
    toks = tokenize(_TV.sub(" ", q or ""))
    i = 0
    while i < len(toks):
        t = toks[i]
        i += 1
        if t in ("AND", "(", ")"):
            continue
        if t == "OR":
            pending_or = True
            continue
        neg = False
        if t.startswith("-"):
            neg, t = True, t[1:]
        if t.startswith("NOT "):
            neg, t = True, t[4:].strip()
        elif t == "NOT" and i < len(toks):
            neg, t = True, toks[i]
            i += 1
        if t == "*":
            continue
        m = re.match(r'^(@?[\w.\-]+):(.+)$', t)
        if not m:
            raise Untranslatable(f"full-text span search `{t}` has no Dash0 span-metric equivalent")
        field, raw = m.group(1).lstrip("@"), m.group(2)
        vals = [v.strip().strip('"') for v in re.split(r"\s+OR\s+", raw.strip("()"))]
        if any(v[:1] in "<>[{" for v in vals):
            raise Untranslatable(f"range search `{t}` has no Dash0 span-metric equivalent")
        new = _field_filter(field, "is_not" if neg else "is", vals, mapping)
        if pending_or:
            last = filters[-1] if filters else None
            if len(new) != 1 or last is None or (last.key, last.op) != (new[0].key, new[0].op) or new[0].op != "is":
                raise Untranslatable("OR across different span fields has no single Dash0 span filter")
            filters[-1] = Filter(last.key, "is", last.values + new[0].values)
        else:
            filters.extend(new)
        pending_or = False
    if pending_or:
        raise Untranslatable("a span search ending in OR has no Dash0 span filter")
    return tuple(filters)


def event_query(aggregation, metric, filters, group_by):
    """A Datadog span aggregation (count, avg/sum/median/pcNN of @duration) -> EventQuery, and notes."""
    agg = (aggregation or "count").lower()
    notes = [SAMPLING_NOTE]
    if agg == "count":
        return EventQuery("spans", "count", filters=filters, group_by=group_by), notes
    if (metric or "").lstrip("@") != "duration":
        raise Untranslatable(f"span `{agg}` of `{metric}` has no Dash0 equivalent (only @duration is a span metric)")
    if agg in ("avg", "sum"):
        return EventQuery("spans", agg, field="duration", filters=filters, group_by=group_by), notes
    if agg in ("median", "max", "min"):
        q = {"median": 0.5, "max": 1.0, "min": 0.0}[agg]
        if agg != "median":
            notes.append(f"span `{agg}` of @duration approximated with a histogram quantile")
        if q == 0.0:
            raise Untranslatable("span `min` of @duration has no Dash0 equivalent")
        return EventQuery("spans", "quantile", field="duration", q=q, filters=filters, group_by=group_by), notes
    m = _QUANTILE.match(agg)
    if m and 0 < float(m.group(1)) <= 100:
        q = float(m.group(1)) / 100
        return EventQuery("spans", "quantile", field="duration", q=q, filters=filters, group_by=group_by), notes
    raise Untranslatable(f"span aggregation `{agg}` has no Dash0 equivalent")


_GROUP_KEYS = {"status": SPAN_STATUS_KEY, "span.kind": KIND_KEY, "span_kind": KIND_KEY}


def group_keys(facets, mapping):
    """Datadog group-by facets -> OTel attribute keys. `status` groups by the span status code (ERROR /
    OK / UNSET, where Datadog shows error / ok); `operation_name` has no span attribute to group by."""
    keys = []
    for f in facets:
        f = f.lstrip("@")
        if f == "operation_name":
            raise Untranslatable("grouping by `operation_name` has no Dash0 span attribute")
        keys.append(_GROUP_KEYS.get(f) or mapping.attr(f, "apm"))
    return tuple(keys)
