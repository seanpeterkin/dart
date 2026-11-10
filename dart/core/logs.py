"""Log filters for Dash0, built from vendor-neutral search terms.

A source parses its own search syntax into terms: (attribute key, "is" | "is_not", [values]), or
(key, "matches" | "not_matches", [RE2 regexes]) for what wildcards cannot say (numeric ranges).
Values may contain `*` / `?` wildcards (LogTable filters also take "exists" / "not_exists" terms and
let the source say whether `?` is a wildcard). The key `otel.log.body` means a full-text match on
the log body. These helpers turn terms into:
  * PromQL matchers on Dash0's built-in `dash0.logs` metric (log counts, log alerts)
  * LogTable panel filters (log stream panels)
"""
import re

from .promql import anchored, quote, to_label, wildcard_regex

BODY = "otel.log.body"
SEVERITY = "otel.log.severity.range"


def promql_matchers(terms):
    """Terms -> PromQL label matchers. A bare `*` value means "has the attribute": an absent label reads
    as "", so it is `!=""` (`=~".*"` would match logs without it too). OR-ed body terms are one alternation."""
    out = []
    for key, op, vals in terms:
        lab = to_label(key)
        if op in ("matches", "not_matches"):
            rx = vals[0] if len(vals) == 1 else "|".join(f"(?:{v})" for v in vals)
            out.append(f'{lab}{"!~" if op == "not_matches" else "=~"}{quote(anchored(rx))}')
        elif key == BODY:
            alt = wildcard_regex(vals[0]) if len(vals) == 1 else "(?:" + "|".join(map(wildcard_regex, vals)) + ")"
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{quote(anchored("(?i).*" + alt + ".*"))}')
        elif "*" in vals:
            out.append(f'{lab}{"=" if op == "is_not" else "!="}""')
        elif len(vals) == 1 and "*" not in vals[0] and "?" not in vals[0]:
            out.append(f'{lab}{"!=" if op == "is_not" else "="}{quote(vals[0])}')
        else:
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{quote(anchored("|".join(wildcard_regex(v) for v in vals)))}')
    return out


def logs_selector(terms, extra=None):
    """`{otel_metric_name="dash0.logs", ...}` for the given terms plus raw extra matchers."""
    parts = ['otel_metric_name="dash0.logs"'] + promql_matchers(terms) + list(extra or [])
    return "{" + ", ".join(parts) + "}"


def _same_length(lo, hi):
    """Patterns for the decimal strings lo..hi of one length (lo <= hi)."""
    if not lo:
        return [""]
    if lo[0] == hi[0]:
        return [lo[0] + p for p in _same_length(lo[1:], hi[1:])]
    rest = len(lo) - 1
    any_rest = "[0-9]" * 1 if rest == 1 else (f"[0-9]{{{rest}}}" if rest else "")
    out, first, last = [], int(lo[0]), int(hi[0])
    if lo[1:] != "0" * rest:
        out += [lo[0] + p for p in _same_length(lo[1:], "9" * rest)]
        first += 1
    tail = []
    if hi[1:] != "9" * rest:
        tail = [hi[0] + p for p in _same_length("0" * rest, hi[1:])]
        last -= 1
    if first <= last:
        out.append((str(first) if first == last else f"[{first}-{last}]") + any_rest)
    return out + tail


def int_range_regex(lo, hi=None):
    """Non-negative integers lo..hi (hi None: no upper bound) -> an RE2 alternation that matches exactly their
    decimal forms (no leading zeros, no sign). Empty when the range is empty."""
    lo = max(lo, 0)
    if hi is not None and lo > hi:
        return ""
    parts = []
    top = hi if hi is not None else 10 ** len(str(lo)) - 1
    n = lo
    while n <= top:
        end = min(top, 10 ** len(str(n)) - 1)
        parts += _same_length(str(n), str(end))
        n = end + 1
    if hi is None:
        parts.append(f"[1-9][0-9]{{{len(str(lo))},}}")
    return "|".join(parts)

# ------------------------------------------------------------------ LogTable panels
# The report shows a LogTable's filters where other panels show PromQL; core.validate skips these.
LOGTABLE_QUERY = "LogTable filters: "

_WILDCARD_OPS = {  # (is, is_not) operator for a single wildcard pattern shape
    "prefix": ("starts_with", "does_not_start_with"),
    "suffix": ("ends_with", "does_not_end_with"),
    "infix": ("contains", "does_not_contain"),
    "regex": ("matches", "does_not_match"),
}


def _wildcard_filter(key, neg, vals, wild):
    """Wildcard values (`5*`, `*.svc`, `*err*`, `a*b`) -> the matching LogTable operator."""
    if len(vals) == 1:
        v = vals[0]
        core = v.strip("*")
        if core and not any(c in core for c in wild):
            shape = ("infix" if v.startswith("*") and v.endswith("*") else
                     "prefix" if v.endswith("*") else "suffix")
            return {"key": key, "operator": _WILDCARD_OPS[shape][neg], "value": core}
    rx = [re.escape(v).replace(r"\*", ".*") for v in vals]
    if "?" in wild:
        rx = [r.replace(r"\?", ".") for r in rx]
    return {"key": key, "operator": _WILDCARD_OPS["regex"][neg], "value": "^(?:" + "|".join(rx) + ")$"}


def logtable_filters(terms, notes, *, q_wildcard):
    """Terms -> LogTable filters (Dash0 attribute filters). Ops: is | is_not | exists | not_exists.

    `*` is a wildcard and a bare `*` value means "has the attribute" (is_set). `?` is a one-character
    wildcard only when `q_wildcard` (Datadog); otherwise it is a literal character (Sentry).
    Raises ValueError for a term no LogTable filter expresses; the caller makes the panel manual."""
    wild = "*?" if q_wildcard else "*"
    filters = []
    for key, op, vals in terms:
        if op in ("exists", "not_exists"):
            if vals:
                raise ValueError(f"`{op}` filter on `{key}` takes no values")
            filters.append({"key": key, "operator": "is_set" if op == "exists" else "is_not_set"})
            continue
        if op in ("matches", "not_matches") and vals:
            rx = vals[0] if len(vals) == 1 else "|".join(f"(?:{v})" for v in vals)
            filters.append({"key": key, "operator": _WILDCARD_OPS["regex"][op == "not_matches"], "value": anchored(rx)})
            continue
        if op not in ("is", "is_not") or not vals:
            raise ValueError(f"`{key}` {op} {list(vals)} is not expressible as a log table filter")
        neg = op == "is_not"
        if key == BODY:
            if len(vals) != 1 or any(c in vals[0] for c in wild):
                raise ValueError(f"full-text search {' OR '.join(map(repr, vals))} is not expressible as a log "
                                 "table filter (one body `contains` value, no wildcards)")
            notes.append(f'full-text search "{vals[0]}" kept as a body `contains` filter')
            filters.append({"key": key, "operator": "does_not_contain" if neg else "contains", "value": vals[0]})
        elif "*" in vals:
            filters.append({"key": key, "operator": "is_not_set" if neg else "is_set"})
        elif any(c in v for v in vals for c in wild):
            filters.append(_wildcard_filter(key, neg, vals, wild))
        elif len(vals) == 1:
            filters.append({"key": key, "operator": op, "value": vals[0]})
        else:
            filters.append({"key": key, "operator": "is_not_one_of" if neg else "is_one_of", "values": vals})
    return filters


def logtable_columns():
    """The default LogTable columns: time, level, service, body. New dicts per call (YAML aliases shared ones)."""
    return [{"key": "otel.log.time", "label": "Time", "colSize": "min-content"},
            {"key": SEVERITY, "label": "Level", "colSize": "min-content"},
            {"key": "service.name", "label": "Service", "colSize": "min-content"},
            {"key": BODY, "label": "Message"}]


def logtable_plugin(filters, columns=None):
    """A LogTable panel plugin, newest first; `columns` defaults to logtable_columns()."""
    return {"kind": "LogTable", "spec": {
        "activeColumns": logtable_columns() if columns is None else columns, "filters": filters,
        "showAttributePreview": True, "sort": {"sortField": "otel.log.time", "sortDirection": "desc"}}}


def logtable_query(filters):
    """The report's query text for a LogTable panel (core.validate skips it: not PromQL)."""
    return f"{LOGTABLE_QUERY}{filters}"
