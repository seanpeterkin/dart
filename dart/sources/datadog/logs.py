"""
Datadog log search syntax -> vendor-neutral log terms (see dart.core.logs).

Datadog-specific: the tokenizer, `status:` and `@facet:` handling, and `$template` variables.
Turning terms into Dash0 PromQL matchers and LogTable filters is shared in core.logs.
"""
import re

from ...core import logs as core_logs

# A negated quoted phrase (-"a b" or NOT "a b") must stay one token, or its words become separate matchers.
_TOKEN = re.compile(r'\s*(-?(?:NOT\s+)?(?:@?[\w.\-]+:(?:"[^"]*"|\([^)]*\)|\[[^\]]*\]|\{[^}]*\}|\S+))|-?(?:NOT\s+)?"[^"]*"|\(|\)|OR\b|AND\b|NOT\b|\S+)')


def tokenize(q):
    """Search tokens. A term that swallowed a closing parenthesis (`status:warn)` in
    `(status:error OR status:warn)`) gives it back as its own token, so grouping is kept."""
    out = []
    for t in (t.strip() for t in _TOKEN.findall(q or "")):
        if not t:
            continue
        closing = 0
        if not t.startswith('"') and not t.endswith('"'):
            while t.endswith(")") and t.count(")") > t.count("("):
                t, closing = t[:-1], closing + 1
        if t:
            out.append(t)
        out.extend([")"] * closing)
    return out


MAX_ALTERNATIVES = 16


class Untranslatable(ValueError):
    """The search has no Dash0 log filter (too many alternatives)."""


_COMPARE = re.compile(r"^(>=|<=|>|<)\s*(\S+)$")
_RANGE = re.compile(r"^([\[{])\s*(\S+)\s+TO\s+(\S+)\s*([\]}])$", re.I)


def _numeric(facet, val):
    """`>=500`, `<5`, `[500 TO 599]`, `{1 TO *}` -> a regex over the attribute's decimal values, or None when
    `val` is not a numeric comparison. Log attributes are compared as text, so only whole-number bounds can be
    matched; anything else is Untranslatable rather than a literal `">=500"` match that never fires."""
    cmp_, rng = _COMPARE.match(val), _RANGE.match(val)
    if not (cmp_ or rng):
        return None

    def bound(b):
        if b == "*":
            return None
        if not re.fullmatch(r"\d+", b):
            raise Untranslatable(f"`{facet}:{val}` compares numbers; only whole-number bounds of 0 or more can be "
                                 "matched on a log attribute")
        return int(b)
    if cmp_:
        n = bound(cmp_.group(2))
        if n is None:
            raise Untranslatable(f"`{facet}:{val}` has no bound")
        lo, hi = {">=": (n, None), ">": (n + 1, None), "<=": (0, n), "<": (0, n - 1)}[cmp_.group(1)]
    else:
        lo, hi = bound(rng.group(2)), bound(rng.group(3))
        lo = 0 if lo is None else lo + (rng.group(1) == "{")
        hi = None if hi is None else hi - (rng.group(4) == "}")
    rx = core_logs.int_range_regex(lo, hi)
    if not rx:
        raise Untranslatable(f"`{facet}:{val}` matches no value")
    return rx

def _term(t, mapping, notes):
    """One search token (`status:error`, `-@http.status_code:5*`, `"text"`) -> (key, op, values), or None."""
    neg = False
    if t.startswith("-"):
        neg, t = True, t[1:]
    if t.startswith("NOT "):
        neg, t = True, t[4:].strip()
    if t == "*":
        return None
    m = re.match(r'^(@?[\w.\-]+):(.+)$', t)
    if m:
        facet, val = m.group(1), m.group(2).strip('"')
        vals = [v.strip().strip('"') for v in re.split(r"\s+OR\s+", val.strip("()"))]
        if facet == "status":
            key = core_logs.SEVERITY
            mapped = []
            for v in vals:
                st = mapping.log_status(v)
                if st is None:
                    notes.append(f"unknown log status `{v}`")
                    st = v.upper()
                mapped.extend(st.lstrip("~").split("|"))
            vals = mapped
        elif facet == "index":
            return None
        elif _numeric(facet, val) is not None:
            return (mapping.log_field(facet), "not_matches" if neg else "matches", [_numeric(facet, val)])
        else:
            key = mapping.log_field(facet)
            vals = [mapping.log_value(facet, v) for v in vals]
    else:
        key, vals = core_logs.BODY, [t.strip('"')]
    return (key, "is_not" if neg else "is", vals)


class BoolParser:
    """Datadog search (logs, spans) -> syntax tree. expr := and (OR and)* ; and := unary (AND? unary)* ;
    unary := NOT unary | ( expr ) | term. Juxtaposition is AND. `term_fn(token)` returns the terms one
    token stands for (ANDed), or None for a token that filters nothing."""

    def __init__(self, toks, term_fn):
        self.toks, self.i, self.term_fn = toks, 0, term_fn

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else None

    def expr(self):
        nodes = [self.conj()]
        while self.peek() == "OR":
            self.i += 1
            nodes.append(self.conj())
        return nodes[0] if len(nodes) == 1 else ("or", nodes)

    def conj(self):
        nodes = []
        while self.peek() not in (None, "OR", ")"):
            if self.peek() == "AND":
                self.i += 1
                continue
            nodes.append(self.unary())
        return ("and", nodes)

    def unary(self):
        t = self.toks[self.i]
        self.i += 1
        if t == "NOT":
            return ("not", self.unary()) if self.peek() not in (None, "OR", ")") else ("and", [])
        if t == "(":
            node = self.expr()
            if self.peek() == ")":
                self.i += 1
            return node
        if t == ")":
            return ("and", [])
        terms = self.term_fn(t)
        return ("terms", terms) if terms else ("and", [])


_FLIP = {"is": "is_not", "is_not": "is", "matches": "not_matches", "not_matches": "matches"}


def _flip(term):
    key, op, vals = term
    return (key, _FLIP[op], vals)


def dnf(node, flip, error=None):
    """Syntax tree -> OR of conjunctions, NOT pushed onto the terms with `flip` (De Morgan). More than
    MAX_ALTERNATIVES raises `error` (never a truncated, wider filter)."""
    error = error or Untranslatable
    kind, val = node
    if kind == "terms":
        return [list(val)]
    if kind == "or":
        return [c for n in val for c in dnf(n, flip, error)]
    if kind == "and":
        out = [[]]
        for n in val:
            out = [a + b for a in out for b in dnf(n, flip, error)]
            if len(out) > MAX_ALTERNATIVES:
                raise error(f"search expands to more than {MAX_ALTERNATIVES} alternatives")
        return out
    out = [[]]   # not
    for conj in dnf(val, flip, error):
        out = [a + [flip(t)] for a in out for t in conj] if conj else []
        if len(out) > MAX_ALTERNATIVES:
            raise error(f"search expands to more than {MAX_ALTERNATIVES} alternatives")
    return out


def _merge(conjs):
    """Single-term alternatives on one field (`status:error OR status:warn`) are one term with both values;
    the same inside a conjunction (`(a OR b)` grouped on one field)."""
    if len(conjs) > 1 and all(len(c) == 1 for c in conjs):
        keys = {(c[0][0], c[0][1]) for c in conjs}
        if len(keys) == 1 and next(iter(keys))[1] == "is":
            key, op = next(iter(keys))
            return [[(key, op, [v for c in conjs for v in c[0][2]])]]
    changed = True
    while changed and len(conjs) > 1:   # alternatives that differ only in one value of one field
        changed = False
        for a in range(len(conjs)):
            for b in range(a + 1, len(conjs)):
                x, y = conjs[a], conjs[b]
                only_x = [t for t in x if t not in y]
                only_y = [t for t in y if t not in x]
                if len(x) == len(y) and len(only_x) == len(only_y) == 1 and only_x[0][:2] == only_y[0][:2] \
                        and only_x[0][1] == "is":
                    merged = (only_x[0][0], "is", only_x[0][2] + only_y[0][2])
                    conjs[a] = [merged if t == only_x[0] else t for t in x]
                    del conjs[b]
                    changed = True
                    break
            if changed:
                break
    return conjs


def parse_alternatives(q, mapping, ctx_notes):
    """Datadog log search -> OR of conjunctions of (attr_key, op, values) terms (op is|is_not; body terms
    use key otel.log.body). One conjunction is one selector; several become a union of selectors."""
    toks = tokenize(q)
    if "OR" in toks and "(" not in toks and any(t not in ("OR", "AND", "NOT") for t in toks) and len(toks) > 3:
        ctx_notes.append("OR mixed with AND without parentheses is read as `a OR (b AND c)`; add parentheses "
                         "in Datadog if the search means something else")
    conjs = []
    tree = BoolParser(toks, lambda t: [term] if (term := _term(t, mapping, ctx_notes)) else None).expr()
    for c in dnf(tree, _flip):
        if c not in conjs:
            conjs.append(c)
    return _merge(conjs) or [[]]


def parse_search(q, mapping, ctx_notes):
    """-> list of terms ANDed (one conjunction). A search that needs a union raises Untranslatable."""
    conjs = parse_alternatives(q, mapping, ctx_notes)
    if len(conjs) != 1:
        raise Untranslatable("an OR across different log fields has no single Dash0 log filter")
    return conjs[0]


_TV = re.compile(r"(?:@?[\w.\-]+:)?\$(\w+)(?:\.value)?")


_NEG_TV = re.compile(r"(?:^|[\s(])(?:-|NOT\s+)(?:@?[\w.\-]+:)?\$\w+")
_OR_TV = re.compile(r"\bOR\s+(?:@?[\w.\-]+:)?\$\w+|(?:@?[\w.\-]+:)?\$\w+(?:\.value)?\s+OR\b")


def check_variables(q, error):
    """Template variables become Dash0 filter variables on every selector: one under NOT or inside an OR
    would be applied as a plain AND, so those searches raise `error`."""
    if _NEG_TV.search(q or ""):
        raise error("a negated template variable has no Dash0 equivalent (filter variables cannot be negated)")
    if _OR_TV.search(q or ""):
        raise error("an OR with a template variable has no single Dash0 filter")


def group_label(facet, mapping):
    """The `dash0.logs` label a log facet groups by: `status` is the log severity, not an attribute."""
    facet = facet.strip().strip('"')
    return core_logs.to_label(core_logs.SEVERITY if facet == "status" else mapping.log_field(facet))

def logs_selectors(q, mapping, notes, extra=None):
    """Datadog log search -> `dash0.logs` selectors, one per alternative (a union when the search ORs
    different fields). `$var` template variables become Dash0 filter variables."""
    check_variables(q, Untranslatable)
    tvs = [f"${m}" for m in _TV.findall(q or "")]
    return [core_logs.logs_selector(terms, tvs + list(extra or []))
            for terms in parse_alternatives(_TV.sub(" ", q or ""), mapping, notes)]


def logs_selector(q, mapping, notes, extra=None):
    """The single `dash0.logs` selector of a search; Untranslatable when it needs a union."""
    sels = logs_selectors(q, mapping, notes, extra)
    if len(sels) != 1:
        raise Untranslatable("an OR across different log fields has no single Dash0 log filter")
    return sels[0]


def logtable_filters(q, mapping, notes):
    """Datadog log search -> LogTable filters (`?` is Datadog's one-character wildcard). Raises ValueError
    when a term has no LogTable filter."""
    if _TV.search(q or ""):
        notes.append("template variables inside a log stream query are not applied to LogTable filters")
    try:
        terms = parse_search(_TV.sub(" ", q or ""), mapping, notes)
    except Untranslatable as e:
        raise ValueError(str(e)) from None
    return core_logs.logtable_filters(terms, notes, q_wildcard=True)
