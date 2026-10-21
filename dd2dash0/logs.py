"""
Datadog log search syntax -> Dash0.

Two targets:
  * PromQL matchers on Dash0's built-in `dash0.logs` metric (log counts, log monitors)
  * LogTable panel filters (log stream widgets)
"""
import re

from .mapping import to_label

_TOKEN = re.compile(r'\s*(-?(?:NOT\s+)?(?:@?[\w.\-]+:(?:"[^"]*"|\([^)]*\)|\S+))|"[^"]*"|\(|\)|OR\b|AND\b|NOT\b|\S+)')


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


def _re(v):
    return re.escape(v).replace(r"\*", ".*")


def promql_matchers(terms):
    out = []
    for key, op, vals in terms:
        lab = to_label(key)
        if key == "otel.log.body":
            rx = "(?i).*" + _re(vals[0]) + ".*"
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}"{rx}"')
        elif len(vals) == 1 and "*" not in vals[0]:
            out.append(f'{lab}{"!=" if op == "is_not" else "="}"{vals[0]}"')
        else:
            out.append(f'{lab}{"!~" if op == "is_not" else "=~"}"{"|".join(_re(v) for v in vals)}"')
    return out


_TV = re.compile(r"(?:@?[\w.\-]+:)?\$(\w+)(?:\.value)?")


def logs_selector(q, mapping, notes, extra=None):
    tvs = [f"${m}" for m in _TV.findall(q or "")]
    terms = parse_search(_TV.sub(" ", q or ""), mapping, notes)
    parts = ['otel_metric_name="dash0.logs"'] + promql_matchers(terms) + tvs + list(extra or [])
    return "{" + ", ".join(parts) + "}"


def logtable_filters(q, mapping, notes):
    filters = []
    if _TV.search(q or ""):
        notes.append("template variables inside a log stream query are not applied to LogTable filters")
    for key, op, vals in parse_search(_TV.sub(" ", q or ""), mapping, notes):
        if key == "otel.log.body":
            notes.append(f'full-text search "{vals[0]}" kept as a body `contains` filter')
            filters.append({"key": key, "operator": "contains" if op == "is" else "does_not_contain", "value": vals[0]})
        elif len(vals) == 1 and "*" not in vals[0]:
            filters.append({"key": key, "operator": op, "value": vals[0]})
        else:
            filters.append({"key": key, "operator": "is_one_of" if op == "is" else "is_not_one_of", "values": vals})
    return filters
