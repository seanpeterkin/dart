"""
Datadog log search syntax -> vendor-neutral log terms (see dart.core.logs).

Datadog-specific: the tokenizer, `status:` and `@facet:` handling, and `$template` variables.
Turning terms into Dash0 PromQL matchers and LogTable filters is shared in core.logs.
"""
import re

from ...core import logs as core_logs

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
                key = core_logs.SEVERITY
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
                vals = [mapping.log_value(facet, v) for v in vals]
        else:
            key, vals = core_logs.BODY, [t.strip('"')]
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


_TV = re.compile(r"(?:@?[\w.\-]+:)?\$(\w+)(?:\.value)?")


def logs_selector(q, mapping, notes, extra=None):
    """Datadog log search -> `dash0.logs` selector. `$var` template variables become Dash0 filter variables."""
    tvs = [f"${m}" for m in _TV.findall(q or "")]
    terms = parse_search(_TV.sub(" ", q or ""), mapping, notes)
    return core_logs.logs_selector(terms, tvs + list(extra or []))


def logtable_filters(q, mapping, notes):
    """Datadog log search -> LogTable filters (`?` is Datadog's one-character wildcard). Raises ValueError
    when a term has no LogTable filter."""
    if _TV.search(q or ""):
        notes.append("template variables inside a log stream query are not applied to LogTable filters")
    return core_logs.logtable_filters(parse_search(_TV.sub(" ", q or ""), mapping, notes), notes, q_wildcard=True)
