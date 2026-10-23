"""Log filters for Dash0, built from vendor-neutral search terms.

A source parses its own search syntax into terms: (attribute key, "is" | "is_not", [values]).
Values may contain `*` / `?` wildcards. The key `otel.log.body` means a full-text match on
the log body. These helpers turn terms into:
  * PromQL matchers on Dash0's built-in `dash0.logs` metric (log counts, log alerts)
  * LogTable panel filters (log stream panels)
"""
import re

from .promql import quote, to_label, wildcard_regex

BODY = "otel.log.body"
SEVERITY = "otel.log.severity.range"


def promql_matchers(terms):
    out = []
    for key, op, vals in terms:
        lab = to_label(key)
        if key == BODY:
            rx = "(?i).*" + wildcard_regex(vals[0]) + ".*"
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{quote(rx)}')
        elif len(vals) == 1 and "*" not in vals[0] and "?" not in vals[0]:
            out.append(f'{lab}{"!=" if op == "is_not" else "="}{quote(vals[0])}')
        else:
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{quote("|".join(wildcard_regex(v) for v in vals))}')
    return out


def logs_selector(terms, extra=None):
    """`{otel_metric_name="dash0.logs", ...}` for the given terms plus raw extra matchers."""
    parts = ['otel_metric_name="dash0.logs"'] + promql_matchers(terms) + list(extra or [])
    return "{" + ", ".join(parts) + "}"


_WILDCARD_OPS = {  # (is, is_not) operator for a single wildcard pattern shape
    "prefix": ("starts_with", "does_not_start_with"),
    "suffix": ("ends_with", "does_not_end_with"),
    "infix": ("contains", "does_not_contain"),
    "regex": ("matches", "does_not_match"),
}


def _wildcard_filter(key, op, vals):
    """Wildcard values (`5*`, `*.svc`, `*err*`, `a*b`) -> the matching LogTable operator."""
    neg = op == "is_not"
    if len(vals) == 1:
        v = vals[0]
        core = v.strip("*")
        if "*" not in core and "?" not in core and core:
            shape = ("infix" if v.startswith("*") and v.endswith("*") else
                     "prefix" if v.endswith("*") else "suffix")
            return {"key": key, "operator": _WILDCARD_OPS[shape][neg], "value": core}
    rx = "^(?:" + "|".join(re.escape(v).replace(r"\*", ".*").replace(r"\?", ".") for v in vals) + ")$"
    return {"key": key, "operator": _WILDCARD_OPS["regex"][neg], "value": rx}


def logtable_filters(terms, notes):
    filters = []
    for key, op, vals in terms:
        if key == BODY:
            notes.append(f'full-text search "{vals[0]}" kept as a body `contains` filter')
            filters.append({"key": key, "operator": "contains" if op == "is" else "does_not_contain", "value": vals[0]})
        elif any("*" in v or "?" in v for v in vals):
            filters.append(_wildcard_filter(key, op, vals))
        elif len(vals) == 1:
            filters.append({"key": key, "operator": op, "value": vals[0]})
        else:
            filters.append({"key": key, "operator": "is_one_of" if op == "is" else "is_not_one_of", "values": vals})
    return filters
