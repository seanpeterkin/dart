"""
Datadog log search syntax -> Dash0.

Two targets:
  * PromQL matchers on Dash0's built-in `dash0.logs` metric (log counts, log monitors)
  * LogTable panel filters (log stream widgets)
"""
import re

from .ddquery import _q, _wild
from .mapping import to_label

# A negated quoted phrase (-"a b" or NOT "a b") must stay one token, or its words become separate matchers.
_TOKEN = re.compile(r'\s*(-?(?:NOT\s+)?(?:@?[\w.\-]+:(?:"[^"]*"|\([^)]*\)|\S+))|-?(?:NOT\s+)?"[^"]*"|\(|\)|OR\b|AND\b|NOT\b|\S+)')


def tokenize(q):
    return [t.strip() for t in _TOKEN.findall(q or "") if t.strip()]


def parse_search(q, mapping, ctx_notes):
    """-> list of (attr_key, op, values) with op in is|is_not ; body terms use key otel.log.body"""
    terms, i = [], 0
    toks = tokenize(q)
    pending_or = False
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
        if m:
            facet, val = m.group(1), m.group(2).strip('"')
            vals = [v.strip().strip('"') for v in re.split(r"\s+OR\s+", val.strip("()"))]
            if facet == "status":
                key = "otel.log.severity.range"
                mapped = []
                for v in vals:
                    s = mapping.log_status(v)
                    if s is None:
                        ctx_notes.append(f"unknown log status `{v}`")
                        s = v.upper()
                    mapped.extend(s.lstrip("~").split("|"))
                vals = mapped
            elif facet == "index":
                continue
            else:
                key = mapping.log_field(facet)
        else:
            key, vals = "otel.log.body", [t.strip('"')]
        term = (key, "is_not" if neg else "is", vals)
        if pending_or and terms and terms[-1][0] == key and terms[-1][1] == term[1]:
            terms[-1] = (key, term[1], terms[-1][2] + vals)
        elif pending_or:
            ctx_notes.append("OR across different log fields cannot be expressed as one filter; treated as AND")
            terms.append(term)
        else:
            terms.append(term)
        pending_or = False
    return terms


def promql_matchers(terms):
    """Terms -> PromQL label matchers. Values go through the same RE2 escaping and PromQL string
    quoting as metric queries: Python's re.escape emits escapes such as `\\ ` and `\\.` that PromQL
    strings reject."""
    out = []
    for key, op, vals in terms:
        lab = to_label(key)
        if key == "otel.log.body":
            rx = "(?i).*" + _wild(vals[0]) + ".*"
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{_q(rx)}')
        elif len(vals) == 1 and "*" not in vals[0] and "?" not in vals[0]:
            out.append(f'{lab}{"!=" if op == "is_not" else "="}{_q(vals[0])}')
        else:
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}{_q("|".join(_wild(v) for v in vals))}')
    return out


_TV = re.compile(r"(?:@?[\w.\-]+:)?\$(\w+)(?:\.value)?")


def logs_selector(q, mapping, notes, extra=None):
    tvs = [f"${m}" for m in _TV.findall(q or "")]
    terms = parse_search(_TV.sub(" ", q or ""), mapping, notes)
    parts = ['otel_metric_name="dash0.logs"'] + promql_matchers(terms) + tvs + list(extra or [])
    return "{" + ", ".join(parts) + "}"


_WILDCARD_OPS = {  # (is, is_not) operator for a single wildcard pattern shape
    "prefix": ("starts_with", "does_not_start_with"),
    "suffix": ("ends_with", "does_not_end_with"),
    "infix": ("contains", "does_not_contain"),
    "regex": ("matches", "does_not_match"),
}


def _wildcard_filter(key, op, vals):
    """Datadog wildcard values (`5*`, `*.svc`, `*err*`, `a*b`) -> the matching LogTable operator."""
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


def logtable_filters(q, mapping, notes):
    filters = []
    if _TV.search(q or ""):
        notes.append("template variables inside a log stream query are not applied to LogTable filters")
    for key, op, vals in parse_search(_TV.sub(" ", q or ""), mapping, notes):
        if key == "otel.log.body":
            notes.append(f'full-text search "{vals[0]}" kept as a body `contains` filter')
            filters.append({"key": key, "operator": "contains" if op == "is" else "does_not_contain", "value": vals[0]})
        elif any("*" in v or "?" in v for v in vals):
            filters.append(_wildcard_filter(key, op, vals))
        elif len(vals) == 1:
            filters.append({"key": key, "operator": op, "value": vals[0]})
        else:
            filters.append({"key": key, "operator": "is_one_of" if op == "is" else "is_not_one_of", "values": vals})
    return filters
