"""
Datadog metric query language -> PromQL against Dash0's OTel data model.

Handles the three shapes customers actually have:
  * legacy request strings:  "avg:system.cpu.user{env:prod} by {host}, sum:x{*}"
  * formulas over named queries: "100 * a / b", "week_before(q)", "top(q, 10, 'mean', 'desc')"
  * monitor queries: "avg(last_5m):sum:x{a:b} by {c}.as_count() / sum:y{*}.as_count() > 5"

The output is PromQL that selects OTel metrics by `otel_metric_name`, which is
how Dash0 stores everything it ingests over OTLP, with Datadog tag names mapped
back to the OTel attribute names they came from.
"""
import dataclasses
import fnmatch
import math
import re
from dataclasses import dataclass, field
from typing import List, Optional

from ...core.assets import seconds
from ...core.eventquery import SPAN_COUNT_METRIC, SPAN_DURATION_METRIC, SPAN_LATENCY_METRIC
from ...core.promql import anchor_regexes, anchored, exists_matcher, matches_any_value, quote, wildcard_regex
from .mapping import Mapping

# ---------------------------------------------------------------------------
# AST
# ---------------------------------------------------------------------------


@dataclass
class MQ:
    """One Datadog metric query: agg:metric{filters} by {groups}.modifiers()"""
    raw: str
    agg: Optional[str]
    metric: str
    filters: List[str]
    groups: List[str]
    modifiers: List[tuple]  # (name, [args])
    # The scope as an OR of conjunctions; one entry (`filters`) unless the scope ORs different tags,
    # which becomes a union of selectors.
    alts: List[List[str]] = field(default_factory=list)

    def conjunctions(self):
        return self.alts or [self.filters]


@dataclass
class Num:
    value: str


@dataclass
class Ref:
    name: str


@dataclass
class Str:
    value: str


@dataclass
class Bin:
    op: str
    left: object
    right: object


@dataclass
class Neg:
    expr: object


@dataclass
class Raw:
    """An already translated PromQL operand (a span or log query that a formula refers to). `shifted`
    rebuilds it with an offset (week_before / timeshift); without it an offset cannot be applied."""
    expr: str
    groups: List[str]
    shifted: Optional[object] = None   # callable(offset) -> expression


@dataclass
class Call:
    name: str
    args: list


class TranslationError(Exception):
    pass


class Untranslatable(TranslationError):
    """The query parses, but has no faithful Dash0 equivalent: no rule and no panel query is written."""


# ---------------------------------------------------------------------------
# Parsing
# ---------------------------------------------------------------------------

_MQ_RE = re.compile(
    r"""(?:(?P<agg>(?:avg|sum|min|max|count|p\d+(?:\.\d+)?)):)?   # space aggregation
        (?P<metric>[A-Za-z_][\w.]*)                                 # metric name
        \{(?P<filters>[^}]*)\}                                      # scope
        (?:\s*by\s*\{(?P<by>[^}]*)\})?                              # grouping
        (?P<mods>(?:\s*\.\s*\w+\([^()]*\))*)                        # .as_count() .rollup(avg, 60) ...
    """, re.X)
_MOD_RE = re.compile(r"\.\s*(\w+)\(([^()]*)\)")


def _split_top(s, sep=","):
    """Split on sep at paren/brace depth 0 and outside quotes."""
    out, depth, cur, q = [], 0, [], None
    for ch in s:
        if q:
            cur.append(ch)
            if ch == q:
                q = None
            continue
        if ch in "'\"":
            q = ch
        elif ch in "({[":
            depth += 1
        elif ch in ")}]":
            depth -= 1
        if ch == sep and depth == 0:
            out.append("".join(cur))
            cur = []
        else:
            cur.append(ch)
    out.append("".join(cur))
    return [x.strip() for x in out if x.strip()]


_SCOPE_TOKEN = re.compile(r"""\s*(?:
      (?P<lp>\()                                # grouping (`key:(a OR b)` is one term, below)
    | (?P<rp>\))
    | (?P<comma>,)
    | (?P<op>AND|OR|NOT)(?=[\s(]|$)
    | (?P<in>[\w.\-/@]+\s+(?:NOT\s+)?IN\s*\([^)]*\))
    | (?P<term>!?(?:\*|[\w.\-/@$]+(?::(?:\([^)]*\)|[^\s,()]+))?))
    )""", re.X)


def _scope_tokens(scope):
    pos, out = 0, []
    while pos < len(scope):
        if scope[pos:].strip() == "":
            break
        m = _SCOPE_TOKEN.match(scope, pos)
        if not m or m.end() == pos:
            raise TranslationError(f"cannot parse scope at {scope[pos:][:30]!r}")
        kind = m.lastgroup
        out.append((kind, m.group(kind).strip()))
        pos = m.end()
    return out


def _term_key(term):
    t = term.lstrip("!")
    m = re.match(r"^([\w.\-/@]+)(?::|\s+(?:NOT\s+)?IN\s*\()", t)
    return m.group(1) if m else None


def _term_values(term):
    """`key:v` / `key:(a OR b)` -> [values]; None when the term has another shape."""
    m = re.match(r"^!?[\w.\-/@]+:(.+)$", term)
    if not m:
        return None
    return [v.strip() for v in re.split(r"\s+OR\s+", m.group(1).strip("()"))]


class _ScopeParser:
    """Datadog boolean scope -> syntax tree of terms in the single-term syntax translate_filter reads.

    expr := and (OR and)* ; and := unary ((AND | ,) unary)* ; unary := NOT unary | ( expr ) | term"""

    def __init__(self, scope):
        self.toks, self.i = _scope_tokens(scope), 0

    def peek(self):
        return self.toks[self.i] if self.i < len(self.toks) else (None, None)

    def take(self):
        tok = self.peek()
        self.i += 1
        return tok

    def parse(self):
        node = self.expr()
        if self.i != len(self.toks):
            raise TranslationError(f"unexpected {self.peek()[1]!r} in scope")
        return node

    def expr(self):
        nodes = [self.conj()]
        while self.peek() == ("op", "OR"):
            self.take()
            nodes.append(self.conj())
        return nodes[0] if len(nodes) == 1 else ("or", nodes)

    def conj(self):
        nodes = [self.unary()]
        while self.peek()[0] == "comma" or self.peek() == ("op", "AND"):
            self.take()
            nodes.append(self.unary())
        return nodes[0] if len(nodes) == 1 else ("and", nodes)

    def unary(self):
        kind, val = self.take()
        if (kind, val) == ("op", "NOT"):
            return ("not", self.unary())
        if kind == "lp":
            node = self.expr()
            if self.take()[0] != "rp":
                raise TranslationError("missing ) in scope")
            return node
        if kind in ("term", "in"):
            return ("term", val)
        raise TranslationError(f"unexpected {val!r} in scope")


MAX_ALTERNATIVES = 16   # a scope that expands to more conjunctions than this is left for a person


def _negate(term):
    return term[1:] if term.startswith("!") else "!" + term


def _dnf(node, scope):
    """Syntax tree -> OR of conjunctions (lists of terms), with NOT pushed onto the terms (De Morgan)."""
    kind, val = node
    if kind == "term":
        return [[val]]
    if kind == "or":
        alts = [c for n in val for c in _dnf(n, scope)]
        # `host:a OR host:b OR ...` is one regex term, not N alternatives that count towards the cap
        if all(len(c) == 1 for c in alts):
            merged = alts[0][0]
            for c in alts[1:]:
                merged = merged and (merged if c[0] == merged else _same_key_values(merged, c[0]))
            if merged and not merged.startswith("!"):
                return [[merged]]
        return alts
    if kind == "and":
        out = [[]]
        for n in val:
            out = [a + b for a in out for b in _dnf(n, scope)]
            if len(out) > MAX_ALTERNATIVES:   # never truncate: a dropped conjunct would widen the selector
                raise Untranslatable(f"scope `{scope}` expands to more than {MAX_ALTERNATIVES} alternatives")
        return out
    if kind == "not":   # NOT (c1 OR c2) = NOT c1 AND NOT c2 ; NOT (t1 AND t2) = !t1 OR !t2
        out = [[]]
        for conj in _dnf(val, scope):
            out = [a + [_negate(t)] for a in out for t in conj]
            if len(out) > MAX_ALTERNATIVES:
                raise Untranslatable(f"scope `{scope}` expands to more than {MAX_ALTERNATIVES} alternatives")
        return out
    raise TranslationError(f"unsupported scope `{scope}`")


def _same_key_values(a, b):
    """`k:x` and `k:y` (both positive, or both negated) -> merged term `k:(x OR y)`; None otherwise."""
    if a.startswith("!") != b.startswith("!"):
        return None
    ka, kb = _term_key(a), _term_key(b)
    va, vb = _term_values(a), _term_values(b)
    if ka is None or ka != kb or va is None or vb is None or any(v.startswith("$") for v in va + vb):
        return None   # `env:prod OR env:$env` stays two selectors: a variable is not a regex value
    return ("!" if a.startswith("!") else "") + f"{ka}:({' OR '.join(dict.fromkeys(va + vb))})"


def _tidy(conj):
    """Drop `*` terms and duplicates; `!k:a AND !k:b` is `!k:(a OR b)` (one regex matcher)."""
    out = []
    for t in conj:
        if t == "!*":
            raise Untranslatable("`NOT *` in a scope matches no series")
        if t == "*" or t in out:
            continue
        merged = next(((i, m) for i, u in enumerate(out) if u.startswith("!") and t.startswith("!")
                       for m in [_same_key_values(u, t)] if m), None)
        if merged:
            out[merged[0]] = merged[1]
        else:
            out.append(t)
    return out


def _merge_alternatives(conjs):
    """Conjunctions that differ only in one positive term on the same key merge into `key:(a OR b)`:
    `env:prod OR env:staging` stays a single selector with a regex."""
    changed = True
    while changed and len(conjs) > 1:
        changed = False
        for i in range(len(conjs)):
            for j in range(i + 1, len(conjs)):
                a, b = conjs[i], conjs[j]
                only_a = [t for t in a if t not in b]
                only_b = [t for t in b if t not in a]
                if len(a) != len(b) or len(only_a) != 1 or len(only_b) != 1 or only_a[0].startswith("!"):
                    continue
                m = _same_key_values(only_a[0], only_b[0])
                if m:
                    conjs[i] = [m if t == only_a[0] else t for t in a]
                    del conjs[j]
                    changed = True
                    break
            if changed:
                break
    return conjs


def split_scope(scope):
    """Datadog scope -> OR of conjunctions of single-term filters. One conjunction (the usual case:
    `a:b,!c:d,$env`, `a:b AND (c:d OR c:e)`, `NOT a:(x OR y)`, `a IN (x,y)`) is one selector; several
    (`service:a OR peer.service:a`) become a union of selectors."""
    scope = scope.strip()
    if scope in ("", "*"):
        return [[]]
    conjs = []
    for c in _dnf(_ScopeParser(scope).parse(), scope):
        c = _tidy(c)
        if not c:   # one alternative matches everything, so the whole scope does
            return [[]]
        if c not in conjs:
            conjs.append(c)
    conjs = _merge_alternatives(conjs)
    if len(conjs) > MAX_ALTERNATIVES:
        raise Untranslatable(f"scope `{scope}` expands to more than {MAX_ALTERNATIVES} alternatives")
    return conjs


def split_filters(scope):
    """Datadog scope -> list of single-term filters, ANDed. A scope that needs a union of selectors
    (an OR across different tags) raises Untranslatable; translate_mq handles those through split_scope."""
    conjs = split_scope(scope)
    if len(conjs) != 1:
        raise Untranslatable(f"scope `{scope}` has an OR across different tags; no single Dash0 selector")
    return conjs[0]


def parse_mq(m):
    mods = [(name, [a.strip().strip("'\"") for a in _split_top(args)]) for name, args in _MOD_RE.findall(m.group("mods") or "")]
    conjs = split_scope(m.group("filters"))
    return MQ(raw=m.group(0).strip(), agg=m.group("agg"), metric=m.group("metric"),
              filters=conjs[0], alts=conjs if len(conjs) > 1 else [],
              groups=[g.strip() for g in (m.group("by") or "").split(",") if g.strip()],
              modifiers=mods)


class Parser:
    def __init__(self, text):
        self.s = text
        self.i = 0

    def ws(self):
        while self.i < len(self.s) and self.s[self.i].isspace():
            self.i += 1

    def peek(self):
        self.ws()
        return self.s[self.i] if self.i < len(self.s) else ""

    def parse(self):
        e = self.cmp()
        self.ws()
        if self.i != len(self.s):
            raise TranslationError(f"unexpected input at {self.s[self.i:][:30]!r}")
        return e

    def cmp(self):
        """Lowest precedence: formula comparisons such as `query1 < 50`."""
        left = self.expr()
        self.ws()
        m = re.compile(r"(<=|>=|==|!=|<|>)").match(self.s, self.i)
        if m:
            self.i = m.end()
            return Bin(m.group(1), left, self.expr())
        return left

    def expr(self):
        left = self.term()
        while self.peek() in ("+", "-"):
            op = self.s[self.i]
            self.i += 1
            left = Bin(op, left, self.term())
        return left

    def term(self):
        left = self.factor()
        while self.peek() in ("*", "/"):
            op = self.s[self.i]
            self.i += 1
            left = Bin(op, left, self.factor())
        return left

    def factor(self):
        c = self.peek()
        if c == "(":
            self.i += 1
            e = self.cmp()
            if self.peek() != ")":
                raise TranslationError("missing )")
            self.i += 1
            return e
        if c == "-":
            self.i += 1
            return Neg(self.factor())
        if c in "'\"":
            j = self.s.index(c, self.i + 1)
            v = self.s[self.i + 1:j]
            self.i = j + 1
            return Str(v)
        m = _MQ_RE.match(self.s, self.i)
        if m and "{" in m.group(0):
            self.i = m.end()
            return parse_mq(m)
        m = re.compile(r"\d+(\.\d+)?([eE][-+]?\d+)?").match(self.s, self.i)
        if m:
            self.i = m.end()
            if not math.isfinite(float(m.group(0))):
                raise TranslationError(f"number {m.group(0)} is out of range")
            return Num(m.group(0))
        m = re.compile(r"[A-Za-z_]\w*").match(self.s, self.i)
        if m:
            self.i = m.end()
            name = m.group(0)
            if self.peek() == "(":
                self.i += 1
                args = []
                if self.peek() != ")":
                    while True:
                        args.append(self.cmp())
                        if self.peek() == ",":
                            self.i += 1
                            continue
                        if self.peek() == "=":  # kwarg like direction='below'
                            self.i += 1
                            args[-1] = Str(f"{getattr(args[-1], 'name', '')}={self._kwval()}")
                            if self.peek() == ",":
                                self.i += 1
                                continue
                        break
                if self.peek() != ")":
                    raise TranslationError(f"missing ) after {name}(")
                self.i += 1
                return Call(name, args)
            return Ref(name)
        raise TranslationError(f"cannot parse at {self.s[self.i:][:30]!r}")

    def _kwval(self):
        c = self.peek()
        if c in "'\"":
            j = self.s.index(c, self.i + 1)
            v = self.s[self.i + 1:j]
            self.i = j + 1
            return v
        m = re.compile(r"[\w.]+").match(self.s, self.i)
        self.i = m.end()
        return m.group(0)


def parse(text):
    """Datadog query text -> syntax tree; anything malformed is a TranslationError (needs review)."""
    if not isinstance(text, str):
        raise TranslationError(f"query is {type(text).__name__}, not text")
    try:
        return Parser(text.strip()).parse()
    except TranslationError:
        raise
    except (ValueError, IndexError, AttributeError, KeyError, RecursionError, OverflowError) as e:
        raise TranslationError(f"cannot parse query ({type(e).__name__}: {e})") from None


# ---------------------------------------------------------------------------
# Translation
# ---------------------------------------------------------------------------

@dataclass
class Ctx:
    """How a translated query will be used."""
    mapping: Mapping
    mode: str = "dashboard"          # dashboard | monitor
    window: str = "$__interval"      # range for rate/increase
    time_agg: Optional[str] = None   # monitor time aggregation: avg|sum|min|max|last|percentile
    metric_types: dict = field(default_factory=dict)
    metric_units: dict = field(default_factory=dict)   # Datadog metric -> its unit (byte, mebibyte, ...)
    refs: dict = field(default_factory=dict)   # formula name -> AST
    notes: list = field(default_factory=list)
    status: str = "translated"       # translated | approximated | manual
    offset: str = ""
    group_labels: list = field(default_factory=list)
    metric: Optional[str] = None     # the Datadog metric being translated (for per-metric tag mappings)
    per_step: bool = False           # monitor formula leaves: one value per `window` step (see translate_monitor)

    def approx(self, note):
        self.notes.append(note)
        if self.status == "translated":
            self.status = "approximated"

    def manual(self, note):
        self.notes.append(note)
        self.status = "manual"


@dataclass
class PQ:
    """A PromQL fragment plus the labels it is grouped by."""
    expr: str
    groups: Optional[List[str]]  # None = unknown/passthrough
    scalar: bool = False


# Shared with every source: PromQL string quoting and wildcard -> RE2 regex.
_q = quote
_wild = wildcard_regex


def translate_filter(f, ctx, metric_kind="otel"):
    """One DD scope term -> list of PromQL matchers."""
    f = f.strip()
    neg = False
    if f.startswith("$"):
        return [f.split(".")[0]]  # $env or $env.value -> Dash0 filter variable
    if f.startswith("!") or f.upper().startswith("NOT "):
        neg = True
        f = f[1:] if f.startswith("!") else f[4:]
        f = f.strip()
        if f.startswith("$") or re.match(r"^[\w.\-/@]+:\$", f):
            raise Untranslatable(f"negated template variable `!{f}` has no Dash0 equivalent (filter variables "
                                 "cannot be negated)")
    m = re.match(r"^([\w.\-/@]+)\s+(NOT\s+)?IN\s*\((.*)\)$", f, re.I)
    if m:
        key, val_map = ctx.mapping.tag(m.group(1), metric_kind, ctx.metric)
        given = [v.strip().strip("'\"") for v in m.group(3).split(",")]
        raw = [val_map(v) for v in given]
        n = neg ^ bool(m.group(2))
        if any(matches_any_value(v) for v in raw):
            return [exists_matcher(key, n)]
        vals = [_wild(v) for v in raw]
        rx = "|".join(vals)
        # Datadog lowercases tag values; a value the mapping translated is the exact OTel value
        if any(ctx.mapping.case_insensitive(key, v) for o, v in zip(given, raw, strict=True) if v == o):
            rx = "(?i)" + (rx if len(vals) == 1 else f"(?:{rx})")
        return [f'{key}{"!~" if n else "=~"}{_q(anchored(rx))}']
    m = re.match(r"^\(?\s*([\w.\-/@]+):(.+?)\)?$", f)
    if not m:
        # bare tag (DD allows `{production}`): label must exist
        ctx.approx(f"bare tag `{f}` mapped to an existence check")
        key = ctx.mapping.label(f, metric_kind, ctx.metric)
        return [exists_matcher(key, neg)]
    raw_key, val = m.group(1), m.group(2).strip()
    if val.startswith("$"):
        return [val.split(".")[0]]
    ors = [v.strip() for v in re.split(r"\s+OR\s+", val.strip("()"))]
    key, val_map = ctx.mapping.tag(raw_key, metric_kind, ctx.metric)
    known = ctx.mapping.tag_values(raw_key, metric_kind, ctx.metric)
    if known and any(("*" in v or "?" in v) and not matches_any_value(v) for v in ors):
        # `env:prod*` against a value mapping: match the Datadog values, then use what they map to
        expanded = []
        for v in ors:
            hits = [known[k] for k in known if fnmatch.fnmatchcase(k, v.lower())] if ("*" in v or "?" in v) else []
            if hits:
                expanded.extend(hits)
            else:
                expanded.append(v)
                if "*" in v or "?" in v:
                    ctx.approx(f"`{raw_key}:{v}` matches no value of the mapping's `{raw_key}` values; "
                               "kept as a pattern over the OTel values")
        ors = list(dict.fromkeys(expanded))
    vals = [val_map(v) for v in ors]
    if any(matches_any_value(v) for v in vals):  # `tag:*` (or `*` in an OR): the tag is present
        return [exists_matcher(key, neg)]
    # DD lowercases tag values; DD-normalized resource names also lose their case. A value the mapping
    # file translated is the exact OTel value, so it is compared exactly.
    ci = raw_key == "resource_name" or any(ctx.mapping.case_insensitive(key, v)
                                           for o, v in zip(ors, vals, strict=True) if v == o)
    if len(vals) == 1 and "*" not in vals[0] and "?" not in vals[0] and not ci:
        return [f'{key}{"!=" if neg else "="}{_q(vals[0])}']
    rx = "|".join(_wild(v) for v in vals)
    if ci:
        rx = "(?i)" + (rx if len(vals) == 1 else f"(?:{rx})")
    return [f'{key}{"!~" if neg else "=~"}{_q(anchored(rx))}']


def selector(name, filters, ctx, metric_kind="otel", extra=None):
    parts = [f'otel_metric_name={_q(name)}'] + list(extra or [])
    for f in filters:
        if f.strip().startswith("$"):
            if not re.fullmatch(r"\$[A-Za-z_]\w*(?:\.value)?", f.strip()):
                raise TranslationError(f"`{f.strip()}` is not a template variable")
            parts.append(f.strip().split(".")[0])
            continue
        parts.extend(translate_filter(f, ctx, metric_kind))
    for part in parts:
        lab = re.match(r"\s*(\$?[\w.]*)", part).group(1)
        if not lab.startswith("$") and not _LABEL.fullmatch(lab):
            raise Untranslatable(f"`{lab}` is not a valid Dash0 label name")
    return "{" + ", ".join(parts) + "}"


def selectors(name, mq, ctx, metric_kind="otel", extra=None):
    """One selector per alternative of the query's scope (see split_scope)."""
    return [selector(name, conj, ctx, metric_kind, extra) for conj in mq.conjunctions()]


def _each(make, sels):
    """`make(selector)` for each selector, as a union: `(rate(a[5m]) or rate(b[5m]))`. A series both
    selectors match appears once, because `or` keeps the left-hand series of an identical label set."""
    parts = [make(s) for s in sels]
    return parts[0] if len(parts) == 1 else "(" + " or ".join(parts) + ")"


_LABEL = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")


def _by(groups):
    for g in groups:
        if not _LABEL.fullmatch(g):
            raise Untranslatable(f"`{g}` is not a valid Dash0 label name to group by")
    return f" by ({', '.join(groups)})" if groups else ""


def _rng(sel, window, ctx):
    return f"{sel}[{window}]{(' offset ' + ctx.offset) if ctx.offset else ''}"


def _inst(sel, ctx):
    return f"{sel}{(' offset ' + ctx.offset) if ctx.offset else ''}"


def metric_kind_of(mq, ctx):
    """gauge | count | distribution, from DD metadata first, then query shape."""
    t = ctx.metric_types.get(mq.metric)
    if t in ("count", "rate"):
        return "count"
    if t == "distribution":
        return "distribution"
    if t == "gauge":
        return "gauge"
    if mq.agg and mq.agg.startswith("p"):
        return "distribution"
    if any(m[0] in ("as_count", "as_rate") for m in mq.modifiers):
        return "count"
    ctx.approx(f"metric type of `{mq.metric}` unknown; assumed gauge (a counter would need increase/rate)")
    return "gauge"


SPACE = {"avg": "avg", "sum": "sum", "min": "min", "max": "max", "count": "count"}
TIME_FN = {"avg": "avg_over_time", "sum": "sum_over_time", "min": "min_over_time",
           "max": "max_over_time", "last": "last_over_time"}


def translate_mq(mq: MQ, ctx: Ctx) -> PQ:
    ctx.metric = mq.metric
    mods = dict(mq.modifiers)
    agg = mq.agg or "avg"
    for name in mods:
        if name not in ("as_count", "as_rate", "rollup", "fill", "weighted"):
            ctx.approx(f"`.{name}()` has no PromQL equivalent and was dropped")
    if "fill" in mods:
        ctx.notes.append("`.fill()` dropped: Dash0 charts gaps natively")

    # 1. Datadog APM trace metrics -> Dash0 span metrics
    if mq.metric.startswith("trace."):
        return _translate_apm(mq, agg, mods, ctx)

    # 2. Datadog-native infra metrics that the DD exporter derived from OTel hostmetrics
    hm = ctx.mapping.host_metric(mq.metric)
    if hm:
        return _translate_host(mq, agg, mods, hm, ctx)

    # 3. OTel metric that passed through the Datadog exporter. Metrics DD also
    #    remaps (hostmetrics) keep their original under an `otel.` prefix.
    kind = metric_kind_of(mq, ctx)
    if mq.metric.startswith("otel."):
        mq = MQ(mq.raw, mq.agg, mq.metric[len("otel."):], mq.filters, mq.groups, mq.modifiers, mq.alts)
    groups = [ctx.mapping.label(g, metric=ctx.metric) for g in mq.groups]
    sels = selectors(mq.metric, mq, ctx)
    w = ctx.window
    rollup = mods.get("rollup") or []
    rollup_secs = _rollup_secs(rollup)
    if kind == "distribution" and "rollup" in mods and len(mods["rollup"]) > 1 and ctx.mode == "dashboard":
        w = mods["rollup"][1] + "s"
    if kind == "distribution":
        step = rollup_secs or "1m"
        if _per_bucket(ctx):   # e.g. max(last_1h):p95:x -> the max of per-minute p95s
            w = step
        fn = "increase" if ("as_count" in mods or (agg in ("count", "sum") and "as_rate" not in mods)) else "rate"
        inner = f"sum{_by(groups)} ({_each(lambda s: f'{fn}({_rng(s, w, ctx)})', sels)})"
        e = None
        if agg.startswith("p"):
            e = f"histogram_quantile({float(agg[1:]) / 100:g}, {inner.replace('increase(', 'rate(')})"
        elif agg == "avg":
            e = f"histogram_avg({inner.replace('increase(', 'rate(')})"
        elif agg == "count":
            e = f"histogram_count({inner})"
        elif agg == "sum":
            e = f"histogram_sum({inner})"
        elif agg in ("max", "min"):
            ctx.approx(f"`{agg}:` on a distribution approximated with histogram_quantile({1 if agg == 'max' else 0})")
            e = f"histogram_quantile({1 if agg == 'max' else 0}, {inner.replace('increase(', 'rate(')})"
        if e is not None:
            return PQ(_over_window(e, ctx, step) if _per_bucket(ctx) else e, groups)
    if kind == "count":
        fn = "rate" if "as_rate" in mods else "increase"
        sp = SPACE.get(agg, "sum")
        if ctx.mode == "monitor" and ctx.time_agg not in (None, "sum", "avg") or (
                ctx.mode == "monitor" and ctx.time_agg == "avg" and fn == "increase"):
            # e.g. max(last_10m): sum:x.as_count() -> max of per-minute (or per-rollup) counts
            step = rollup_secs or "1m"
            inner = f"{sp}{_by(groups)} ({_each(lambda s: f'{fn}({_rng(s, step, ctx)})', sels)})"
            return PQ(_over_window(inner, ctx, step), groups)
        if ctx.mode == "dashboard" and rollup_secs:
            w = rollup_secs
            ctx.approx(f"`.rollup({', '.join(rollup)})`: each chart point shows the {fn} over the {rollup_secs} "
                       f"before it; Datadog shows one point per {rollup_secs} bucket")
        return PQ(f"{sp}{_by(groups)} ({_each(lambda s: f'{fn}({_rng(s, w, ctx)})', sels)})", groups)
    # gauge
    sp = SPACE.get(agg, "avg")
    if rollup:
        method = rollup[0]
        # `.rollup(max)` without an interval: the method over each chart point or monitor step
        bucket = rollup_secs or (ctx.window if ctx.mode == "dashboard" or ctx.per_step else "1m")
        if method in TIME_FN:
            e = f"{sp}{_by(groups)} ({_each(lambda s: f'{TIME_FN[method]}({_rng(s, bucket, ctx)})', sels)})"
            return PQ(_over_window(e, ctx, bucket), groups)
        ctx.approx(f"`.rollup({', '.join(rollup)})` approximated")
    return PQ(_gauge_over_window(sp, groups, sels, ctx), groups)


# (time aggregation, space aggregation) pairs that commute: the time aggregation can run over every raw
# sample of each series first, which is what Datadog averages; `avg_over_time((avg (x))[5m:1m])` only
# sees one sample a minute (measured: a 10s gauge read 15.27 against Datadog's 16.39, raw samples 16.39).
_COMMUTES = {("avg", "avg"), ("avg", "sum"), ("max", "max"), ("min", "min")}


def _gauge_over_window(sp, groups, sels, ctx):
    t = ctx.time_agg
    if ctx.per_step or ctx.mode == "dashboard":
        # a formula leaf, or a chart point: the average of each step, as Datadog's default gauge rollup
        # (an instant selector reads one sample; measured live, a queue-depth panel read 10% high)
        return f"{sp}{_by(groups)} ({_each(lambda s: f'avg_over_time({_rng(s, ctx.window, ctx)})', sels)})"
    if ctx.mode == "monitor" and (t, sp) in _COMMUTES:
        return f"{sp}{_by(groups)} ({_each(lambda s: f'{TIME_FN[t]}({_rng(s, ctx.window, ctx)})', sels)})"
    return _over_window(f"{sp}{_by(groups)} ({_each(lambda s: _inst(s, ctx), sels)})", ctx)


def _rollup_secs(rollup):
    """`.rollup(method, 300)` -> "300s"; None without an interval. A zero interval is not a bucket."""
    if len(rollup) > 1 and re.fullmatch(r"\d+", rollup[1]):
        if int(rollup[1]) == 0:
            raise TranslationError("`.rollup()` interval must be positive")
        return rollup[1] + "s"
    return None


def _over_window(e, ctx, step="1m"):
    """A monitor's time aggregation over its window (`max(last_1h):` -> max_over_time over 1h of `step`
    buckets), applied after any `.rollup()`; dashboards and `last` keep the expression as it is. A bucket
    as long as the window or longer is the window's only value, so it is returned as it is."""
    if ctx.mode == "monitor" and ctx.time_agg in TIME_FN and ctx.time_agg != "last":
        if seconds(step) >= seconds(ctx.window):
            return e
        return f"{TIME_FN[ctx.time_agg]}(({e})[{ctx.window}:{step}])"
    return e


def _per_bucket(ctx):
    """True when a monitor aggregates per-interval values over its window (avg/sum/min/max of `last_X`)."""
    return ctx.mode == "monitor" and ctx.time_agg in TIME_FN and ctx.time_agg != "last"


def _translate_host(mq, agg, mods, hm, ctx):
    groups = [ctx.mapping.label(g, metric=mq.metric) for g in mq.groups]
    extra = [f'{k}={_q(v)}' if not str(v).startswith("~") else f'{k}=~{_q(anchored(v[1:]))}'
             for k, v in (hm.get("filters") or {}).items()]
    sp = SPACE.get(agg, "avg")
    note = hm.get("note")
    if note:
        ctx.notes.append(note)
    if "expr" in hm:  # templated ratio etc.
        if len(mq.conjunctions()) > 1:
            raise Untranslatable(f"`{mq.metric}` uses a templated mapping; an OR across tags in its scope "
                                 "cannot be filled into the template")
        if mods.get("rollup"):
            ctx.approx(f"`.rollup({', '.join(mods['rollup'])})` not applied to templated `{mq.metric}`")
        filt = "".join(", " + m for f in mq.filters for m in
                       ([f.split(".")[0]] if f.startswith("$") else translate_filter(f, ctx)))
        e = (hm["expr"].replace("{,by}", "".join(", " + g for g in groups if g != "host_name"))
             .replace("{by}", ", ".join(groups)).replace("{filters}", filt).replace("{agg}", sp))
        e = anchor_regexes(e.replace(" by ()", ""))
        e = re.sub(r"by \(([^)]*)\)", lambda m: "by (" + ", ".join(dict.fromkeys(x.strip() for x in m.group(1).split(","))) + ")", e)
        return PQ(_over_window(_host_unit(e, hm, agg, mq.metric, ctx), ctx), groups)
    sels = selectors(hm["otel"], mq, ctx, extra=extra)
    rollup = mods.get("rollup") or []
    rollup_secs = _rollup_secs(rollup)
    if hm.get("kind") == "counter":
        csp = sp   # Datadog averages the per-device rates for `avg:` (3 interfaces: their mean, not their sum)
        if _per_bucket(ctx) and ctx.time_agg != "avg":   # max(last_1h) of a rate: the max of per-minute rates
            step = rollup_secs or "1m"
            e = _over_window(f"{csp}{_by(groups)} ({_each(lambda s: f'rate({_rng(s, step, ctx)})', sels)})", ctx, step)
        else:
            rw = ctx.window if ctx.mode == 'monitor' else '$__interval'
            e = f"{csp}{_by(groups)} ({_each(lambda s: f'rate({_rng(s, rw, ctx)})', sels)})"
    elif rollup and rollup[0] in TIME_FN and rollup_secs:
        e = f"{sp}{_by(groups)} ({_each(lambda s: f'{TIME_FN[rollup[0]]}({_rng(s, rollup_secs, ctx)})', sels)})"
        e = _over_window(e, ctx, rollup_secs)
    else:
        e = _gauge_over_window(sp, groups, sels, ctx)
    return PQ(_host_unit(e, hm, agg, mq.metric, ctx), groups)


_BYTE_UNITS = {"byte": 1, "kibibyte": 1024, "mebibyte": 1048576, "gibibyte": 1073741824,
               "kilobyte": 1000, "megabyte": 1000000, "gigabyte": 1000000000}


def _host_unit(e, hm, agg, metric, ctx):
    """A host metric's `scale` (fraction -> percent) and unit. OTel reports bytes; Datadog has the same metric
    in bytes from the Datadog exporter but in MiB or KiB from the Datadog Agent, so a `bytes` row is divided by
    the unit Datadog's metric metadata names (`divide` in the mapping file overrides it). `count:` counts
    series; scaling their values does not change it."""
    if agg == "count":
        return e
    if hm.get("scale"):
        e = f"{hm['scale']} * {e}"
    divide = hm.get("divide")
    if divide is None and hm.get("bytes"):
        unit = ctx.metric_units.get(metric)
        if unit is None:
            agent = "KiB" if metric.startswith("system.disk.") else "MiB"
            ctx.approx(f"`{metric}`'s unit in Datadog is unknown (the export has no metric metadata for it); "
                       f"assumed bytes, as the Datadog exporter sends. From the Datadog Agent it is in {agent}: "
                       "re-export, or set `divide` for it in the mapping file")
        elif unit not in _BYTE_UNITS:
            ctx.approx(f"`{metric}` is in `{unit}` in Datadog; compared as bytes")
        else:
            divide = _BYTE_UNITS[unit]
            divide = None if divide == 1 else divide
            if divide:
                ctx.notes.append(f"`{metric}` is in {unit}s in Datadog and in bytes in OTel; divided by {divide}")
    elif divide:
        ctx.notes.append(f"`{metric}` divided by {divide} (mapping file)")
    if divide:
        e = f"({e}) / {divide}"
    return e


# dash0.spans.red: SERVER spans, counted before Dash0's sampling rules, with a fixed label set. It answers
# Datadog's trace.* metrics (also computed before sampling) when a query needs nothing else.
RED_LABELS = {"service_name", "deployment_environment_name", "host_name", "service_version", "dash0_operation_name",
              "dash0_operation_type", "otel_span_kind", "otel_span_status_code", "otel_metric_name"}
_MATCHER_LABEL = re.compile(r'(?:^|[{,]\s*)(\w+)\s*(?:=~|!~|!=|=)')
SAMPLING_NOTE = ("Datadog computes `trace.*` metrics from every span before sampling; this query reads "
                 "sampled spans (Dash0's pre-sampling `dash0.spans.red` covers server operations with its "
                 "fixed labels only), so values are lower or shifted when traces are sampled. Set "
                 "`apm_unsampled: true` in the mapping file if every span reaches Dash0")


def _red_compatible(sels, groups):
    """Every label the query filters or groups on exists on dash0.spans.red ($variables are allowed)."""
    used = {lab for sel in sels for lab in _MATCHER_LABEL.findall(sel)} | set(groups)
    return used <= RED_LABELS


def _translate_apm(mq, agg, mods, ctx):
    """trace.<op>.hits / .errors / trace.<op> (latency distribution) -> Dash0 span metrics.

    SERVER operations whose filters and groups exist on dash0.spans.red are read from it: like Datadog's
    trace metrics it is computed from every span before sampling. Anything else (client operations,
    unmapped operations, other attributes) reads the sampled span metrics and says so. Server operations
    always read dash0.spans.red, so migrated rules agree with Dash0's own service views (Dash0 leaves some
    spans out of it by design, so it can sit a few percent below Datadog's hits). `apm_unsampled: true`
    only says the stored spans the other translations read are complete."""
    m = re.match(r"^trace\.(.+?)(\.(hits|errors|duration|apdex|hits\.by_http_status|errors\.by_http_status))?$", mq.metric)
    op, suffix = m.group(1), (m.group(3) or "")
    operation = ctx.mapping.apm_operation(op)
    groups = [ctx.mapping.label(g, "apm", mq.metric) for g in mq.groups]
    if operation is None:
        kind_filter, extra = None, []
        ctx.approx(f"APM operation `{op}` is not in the mapping's `apm_operations`, so every span of the "
                   "service is counted; add it with a span `kind` and `filters` to select its spans")
    else:
        kind_filter, op_filters = operation
        extra = ([f'otel_span_kind="{kind_filter}"'] if kind_filter else []) + op_filters
    if suffix not in ("hits", "errors", "hits.by_http_status", "errors.by_http_status", "", "duration"):
        raise Untranslatable(f"APM metric `{mq.metric}` ({suffix}) has no Dash0 equivalent")
    if suffix.startswith("errors"):
        extra.append('otel_span_status_code="ERROR"')
    red = kind_filter == "SERVER" and _red_compatible(selectors(SPAN_LATENCY_METRIC, mq, ctx, "apm", extra), groups)
    if red:
        ctx.notes.append("read from `dash0.spans.red`, Dash0's RED metric (its service views read it too), which "
                         "Dash0 computes from every span it receives before its sampling rules, as Datadog "
                         "computes `trace.*` metrics")
    elif not ctx.mapping.apm_unsampled():
        ctx.approx(SAMPLING_NOTE)
    w = ctx.window
    if suffix in ("hits", "errors", "hits.by_http_status", "errors.by_http_status"):
        fn = "rate" if "as_rate" in mods else "increase"
        sp = SPACE.get(agg, "sum")
        if red:
            sels = selectors(SPAN_LATENCY_METRIC, mq, ctx, "apm", extra)
            count = lambda s, rng: f"histogram_count({fn}({_rng(s, rng, ctx)}))"   # noqa: E731
        else:
            sels = selectors(SPAN_COUNT_METRIC, mq, ctx, "apm", extra)
            count = lambda s, rng: f"{fn}({_rng(s, rng, ctx)})"   # noqa: E731
        step = _rollup_secs(mods.get("rollup") or []) or "1m"
        if ctx.mode == "monitor" and (ctx.time_agg not in (None, "sum", "avg") or
                                      (ctx.time_agg == "avg" and fn == "increase")):
            # e.g. max(last_10m): sum:trace.x.hits{...}.as_count() -> max of per-minute (per-rollup) counts
            inner = f"{sp}{_by(groups)} ({_each(lambda s: count(s, step), sels)})"
            return PQ(_over_window(inner, ctx, step), groups)
        return PQ(f"{sp}{_by(groups)} ({_each(lambda s: count(s, w), sels)})", groups)
    if suffix == "duration":
        ctx.approx("`trace.*.duration` (total time) approximated as average span duration")
        agg = "avg"
    # latency: dash0.spans.red only holds server operations; every other span kind is in dash0.spans.duration
    sels = selectors(SPAN_LATENCY_METRIC if red else SPAN_DURATION_METRIC, mq, ctx, "apm", extra)
    if _per_bucket(ctx):   # e.g. max(last_1h):p95:trace.x -> the max of per-minute p95s
        w = "1m"
    inner = f"sum{_by(groups)} ({_each(lambda s: f'rate({_rng(s, w, ctx)})', sels)})"
    if agg.startswith("p"):
        e = f"histogram_quantile({float(agg[1:]) / 100:g}, {inner})"
    elif agg == "avg":
        e = f"histogram_avg({inner})"
    elif agg in ("max", "min"):
        ctx.approx(f"`{agg}:` latency approximated with histogram_quantile")
        e = f"histogram_quantile({1 if agg == 'max' else 0}, {inner})"
    else:
        e = f"histogram_count({inner})"
    return PQ(_over_window(e, ctx) if _per_bucket(ctx) else e, groups)


OFFSETS = {"hour_before": "1h", "day_before": "1d", "week_before": "1w", "month_before": "4w"}
PASSTHRU = {"abs": "abs", "log2": "log2", "log10": "log10", "ceil": "ceil", "floor": "floor", "round": "round",
            "sqrt": "sqrt", "exp": "exp"}
SMOOTHERS = {"ewma_3", "ewma_5", "ewma_10", "ewma_20", "median_3", "median_5", "median_7", "median_9",
             "autosmooth", "trend_line", "piecewise_constant"}
UNSUPPORTED = {"anomalies", "forecast", "outliers", "robust_trend"}


def _metric_leaves(node, refs):
    """The metric queries under a formula or function node."""
    if isinstance(node, MQ):
        yield node
    elif isinstance(node, Ref) and node.name in refs:
        yield from _metric_leaves(refs[node.name], refs)
    elif isinstance(node, Bin):
        yield from _metric_leaves(node.left, refs)
        yield from _metric_leaves(node.right, refs)
    elif isinstance(node, Neg):
        yield from _metric_leaves(node.expr, refs)
    elif isinstance(node, Call):
        for a in node.args:
            yield from _metric_leaves(a, refs)


def translate_monitor(node, ctx: Ctx) -> PQ:
    """A monitor query (`max(last_1h): a / b`). Datadog evaluates a formula or function point by point and
    then applies the monitor's time aggregation over the window: `max_over_time((a / b)[1h:1m])`, not
    `max(a) / max(b)`. A lone metric query aggregates its own samples (translate_mq). Datadog's documented
    exception: `sum` or `avg` over `.as_count()` queries aggregates each query over the window first, then
    applies the formula (a ratio of totals)."""
    if isinstance(node, MQ) or not _per_bucket(ctx):
        return translate(node, ctx)
    leaves = list(_metric_leaves(node, ctx.refs))
    if not leaves or (ctx.time_agg in ("sum", "avg") and
                      all(any(m[0] == "as_count" for m in leaf.modifiers) for leaf in leaves)):
        return translate(node, ctx)
    steps = [_rollup_secs(dict(leaf.modifiers).get("rollup") or []) for leaf in leaves]
    step = max((s for s in steps if s), key=seconds, default="1m")
    inner = dataclasses.replace(ctx, time_agg=None, window=step, per_step=True)
    pq = translate(node, inner)
    ctx.status = inner.status
    return PQ(_over_window(pq.expr, ctx, step), pq.groups, pq.scalar)


def translate(node, ctx: Ctx) -> PQ:
    if isinstance(node, MQ):
        return translate_mq(node, ctx)
    if isinstance(node, Num):
        return PQ(node.value, [], scalar=True)
    if isinstance(node, Raw):
        if ctx.offset:
            if node.shifted is None:
                raise Untranslatable("a time shift over this query has no Dash0 equivalent")
            return PQ(node.shifted(ctx.offset), list(node.groups))
        return PQ(node.expr, list(node.groups))
    if isinstance(node, Ref):
        if node.name not in ctx.refs:
            raise TranslationError(f"unknown query reference `{node.name}`")
        return translate(ctx.refs[node.name], ctx)
    if isinstance(node, Neg):
        p = translate(node.expr, ctx)
        return PQ(f"-({p.expr})", p.groups, p.scalar)
    if isinstance(node, Bin):
        if node.op == "/" and isinstance(node.right, Num) and float(node.right.value) == 0:
            raise Untranslatable("division by zero: Datadog shows no value, PromQL returns +Inf (an alert would fire)")
        a, b = translate(node.left, ctx), translate(node.right, ctx)
        match = ""
        if not a.scalar and not b.scalar and a.groups is not None and b.groups is not None and set(a.groups) != set(b.groups):
            if not b.groups:
                # the empty label list is required: `group_left (expr)` would read `(expr)` as the list
                match = " on() group_left()"
            elif not a.groups:
                match = " on() group_right()"
            else:
                common = sorted(set(a.groups) & set(b.groups))
                if not common:
                    raise Untranslatable("formula operands share no group label (a tag mapped to different "
                                         "attributes per metric?); they cannot be joined")
                match = f" on({', '.join(common)}) group_left()"
                ctx.approx("formula operands grouped by different tags; joined on the common tags")
        groups = a.groups if not a.scalar else b.groups
        if a.groups and b.groups and len(b.groups) > len(a.groups):
            groups = b.groups
        return PQ(f"({a.expr}) {node.op}{match} ({b.expr})", groups, a.scalar and b.scalar)
    if isinstance(node, Call):
        return _translate_call(node, ctx)
    if isinstance(node, Str):
        raise TranslationError(f"unexpected string {node.value!r}")
    raise TranslationError(f"unsupported node {node!r}")


def _vector(p):
    """PromQL functions take vectors: a bare number becomes `vector(n)`."""
    return f"vector({p.expr})" if p.scalar else p.expr


def _number(node, fn):
    """A numeric function argument (`5`, `-1`, `-(1)`) as text; anything else is a TranslationError."""
    if isinstance(node, Num):
        return node.value
    if isinstance(node, Neg):
        inner = _number(node.expr, fn)
        return inner[1:] if inner.startswith("-") else "-" + inner
    raise TranslationError(f"`{fn}()` needs a number here, got {node!r}")


def _translate_call(node: Call, ctx: Ctx) -> PQ:
    n, args = node.name, node.args
    if not args:
        raise TranslationError(f"`{n}()` without arguments")
    if n in ("top", "bottom") or re.match(r"^(top|bottom)\d+", n):
        inner = translate(args[0], ctx)
        k = _number(args[1], n) if len(args) > 1 and isinstance(args[1], Num) else (re.sub(r"\D", "", n) or "10")
        direction = args[3].value if len(args) > 3 and isinstance(args[3], Str) else ("asc" if n.startswith("bottom") else "desc")
        fn = "bottomk" if direction == "asc" else "topk"
        return PQ(f"{fn}({k}, {inner.expr})", inner.groups)
    if n in OFFSETS or n == "timeshift":
        prev = ctx.offset
        if n == "timeshift":
            if len(args) < 2:
                raise TranslationError("`timeshift()` needs a shift in seconds")
            secs = abs(int(float(_number(args[1], n))))
            ctx.offset = f"{secs}s" if secs else ""
        else:
            ctx.offset = OFFSETS[n]
        try:
            return translate(args[0], ctx)
        finally:
            ctx.offset = prev
    if n in ("per_second", "per_minute", "per_hour"):
        inner_node = args[0]
        if isinstance(inner_node, Ref):
            inner_node = ctx.refs.get(inner_node.name, inner_node)
        if isinstance(inner_node, MQ):
            inner_node.modifiers = [m for m in inner_node.modifiers if m[0] not in ("as_count",)] + [("as_rate", [])]
            p = translate(inner_node, ctx)
            mult = {"per_second": "", "per_minute": "60 * ", "per_hour": "3600 * "}[n]
            return PQ(f"{mult}{p.expr}", p.groups)
        ctx.approx(f"`{n}()` over a formula approximated")
        return translate(args[0], ctx)
    if n in PASSTHRU:
        p = translate(args[0], ctx)
        return PQ(f"{PASSTHRU[n]}({_vector(p)})", p.groups, p.scalar)
    if n in ("clamp_min", "clamp_max"):
        if len(args) < 2:
            raise TranslationError(f"`{n}()` needs a bound")
        p = translate(args[0], ctx)
        return PQ(f"{n}({_vector(p)}, {_number(args[1], n)})", p.groups, p.scalar)
    if n == "default_zero":
        p = translate(args[0], ctx)
        if p.groups:
            ctx.approx("`default_zero()` on a grouped query dropped: a group with no data has no series in "
                       "Dash0 instead of 0")
            return p
        ctx.notes.append("`default_zero()` kept as `or vector(0)`: a metric that never reaches Dash0 also reads 0, "
                         "so --validate checks the query without the fill")
        return PQ(f"({p.expr}) or vector(0)", p.groups)
    if n in ("diff", "derivative"):
        p = translate(args[0], ctx)
        ctx.approx(f"`{n}()` approximated with deriv() over a 5m subquery")
        return PQ(f"deriv(({p.expr})[5m:1m])", p.groups)
    if n == "cumsum":
        if ctx.mode == "monitor":   # dropping it alerts on a different condition
            raise Untranslatable("`cumsum()` in a monitor has no PromQL equivalent")
        ctx.approx("`cumsum()` has no PromQL equivalent; the per-interval series is shown instead")
        return translate(args[0], ctx)
    if n == "count_nonzero":
        p = translate(args[0], ctx)
        if isinstance(args[0], Bin) and args[0].op in ("<", ">", "<=", ">=", "==", "!="):
            return PQ(f"count({p.expr}) or vector(0)", [])  # series passing the filter; 0 when none
        return PQ(f"count(({p.expr}) != 0)", [])
    if n == "count_not_null":
        p = translate(args[0], ctx)
        return PQ(f"count({p.expr})", [])
    if n in SMOOTHERS:
        ctx.approx(f"smoothing `{n}()` dropped")
        return translate(args[0], ctx)
    if n in UNSUPPORTED:
        ctx.manual(f"`{n}()` (Datadog ML function) has no PromQL equivalent; base query translated, threshold logic needs a human")
        return translate(args[0], ctx)
    ctx.manual(f"function `{n}()` is not supported")
    return translate(args[0], ctx)


# ---------------------------------------------------------------------------
# Helpers used by dashboards/monitors
# ---------------------------------------------------------------------------

def legacy_series(q):
    """'a{..} by {x}, b{..}' -> ['a{..} by {x}', 'b{..}']"""
    return _split_top(q)


def series_name_format(groups):
    if not groups:
        return None
    return " · ".join("{{" + g + "}}" for g in groups)
