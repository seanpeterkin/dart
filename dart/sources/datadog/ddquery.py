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
import re
from dataclasses import dataclass, field
from typing import List, Optional

from ...core.eventquery import SPAN_COUNT_METRIC, SPAN_LATENCY_METRIC
from ...core.promql import exists_matcher, matches_any_value, quote, wildcard_regex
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
    | (?P<term>!?[\w.\-/@$]+(?::(?:\([^)]*\)|[^\s,()]+))?)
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
    """Datadog boolean scope -> a conjunction of terms in the single-term syntax translate_filter reads.

    expr := and (OR and)* ; and := unary ((AND | ,) unary)* ; unary := NOT unary | ( expr ) | term
    A conjunction maps onto one selector. An OR of plain terms on one key becomes `key:(a OR b)` (a
    regex); NOT of that becomes `!key:(a OR b)`. Anything else (an OR across keys, or mixed with AND)
    cannot be a single selector, so it is Untranslatable rather than a merged regex that matches
    something else."""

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


def _flatten(node, scope):
    """Parsed scope -> list of terms ANDed together."""
    kind, val = node
    if kind == "term":
        return [val]
    if kind == "and":
        return [t for n in val for t in _flatten(n, scope)]
    if kind == "not":
        inner = _flatten(val, scope)
        if len(inner) != 1:   # NOT (a AND b) is an OR across terms
            raise Untranslatable(f"scope `{scope}` negates several conditions together; no single Dash0 selector")
        t = inner[0]
        return [t[1:] if t.startswith("!") else "!" + t]
    if kind == "or":
        terms = [_flatten(n, scope) for n in val]
        if any(len(t) != 1 for t in terms):
            raise Untranslatable(f"scope `{scope}` mixes OR with AND; no single Dash0 selector")
        terms = [t[0] for t in terms]
        keys = {_term_key(t) for t in terms}
        values = [_term_values(t) for t in terms]
        if len(keys) != 1 or None in keys or any(t.startswith("!") for t in terms) or None in values:
            raise Untranslatable(f"scope `{scope}` has an OR across different tags; no single Dash0 selector")
        joined = [v for vs in values for v in vs]
        return [f"{keys.pop()}:({' OR '.join(joined)})"]
    raise TranslationError(f"unsupported scope `{scope}`")


def split_filters(scope):
    """Datadog scope -> list of single-term filters, ANDed: `a:b,!c:d,$env`, `a:b AND (c:d OR c:e)`,
    `NOT a:(x OR y)`, `a IN (x,y)`. Boolean forms that are not a conjunction raise Untranslatable."""
    scope = scope.strip()
    if scope in ("", "*"):
        return []
    terms = _flatten(_ScopeParser(scope).parse(), scope)
    return [t for t in terms if t not in ("*", "!*")]


def parse_mq(m):
    mods = [(name, [a.strip().strip("'\"") for a in _split_top(args)]) for name, args in _MOD_RE.findall(m.group("mods") or "")]
    return MQ(raw=m.group(0).strip(), agg=m.group("agg"), metric=m.group("metric"),
              filters=split_filters(m.group("filters")),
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
    return Parser(text.strip()).parse()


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
    refs: dict = field(default_factory=dict)   # formula name -> AST
    notes: list = field(default_factory=list)
    status: str = "translated"       # translated | approximated | manual
    offset: str = ""
    group_labels: list = field(default_factory=list)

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
    m = re.match(r"^([\w.\-/@]+)\s+(NOT\s+)?IN\s*\((.*)\)$", f, re.I)
    if m:
        key = ctx.mapping.label(m.group(1), metric_kind)
        raw = [v.strip().strip("'\"") for v in m.group(3).split(",")]
        n = neg ^ bool(m.group(2))
        if any(matches_any_value(v) for v in raw):
            return [exists_matcher(key, n)]
        vals = [_wild(v) for v in raw]
        return [f'{key}{"!~" if n else "=~"}{_q("|".join(vals))}']
    m = re.match(r"^\(?\s*([\w.\-/@]+):(.+?)\)?$", f)
    if not m:
        # bare tag (DD allows `{production}`): label must exist
        ctx.approx(f"bare tag `{f}` mapped to an existence check")
        key = ctx.mapping.label(f, metric_kind)
        return [exists_matcher(key, neg)]
    raw_key, val = m.group(1), m.group(2).strip()
    if val.startswith("$"):
        return [val.split(".")[0]]
    ors = [v.strip() for v in re.split(r"\s+OR\s+", val.strip("()"))]
    key, val_map = ctx.mapping.tag(raw_key, metric_kind)
    vals = [val_map(v) for v in ors]
    if any(matches_any_value(v) for v in vals):  # `tag:*` (or `*` in an OR): the tag is present
        return [exists_matcher(key, neg)]
    # DD lowercases tag values; DD-normalized resource names also lose their case
    ci = raw_key == "resource_name" or any(ctx.mapping.case_insensitive(key, v) for v in vals)
    if len(vals) == 1 and "*" not in vals[0] and "?" not in vals[0] and not ci:
        return [f'{key}{"!=" if neg else "="}{_q(vals[0])}']
    rx = "|".join(_wild(v) for v in vals)
    if ci:
        rx = "(?i)" + (rx if len(vals) == 1 else f"(?:{rx})")
    return [f'{key}{"!~" if neg else "=~"}{_q(rx)}']


def selector(name, filters, ctx, metric_kind="otel", extra=None):
    parts = [f'otel_metric_name={_q(name)}'] + list(extra or [])
    for f in filters:
        if re.match(r"^\$\w+", f.strip()):
            parts.append(f.strip().split(".")[0])
            continue
        parts.extend(translate_filter(f, ctx, metric_kind))
    return "{" + ", ".join(parts) + "}"


def _by(groups):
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
        mq = MQ(mq.raw, mq.agg, mq.metric[len("otel."):], mq.filters, mq.groups, mq.modifiers)
    groups = [ctx.mapping.label(g) for g in mq.groups]
    sel = selector(mq.metric, mq.filters, ctx)
    w = ctx.window
    if kind == "distribution" and "rollup" in mods and len(mods["rollup"]) > 1 and ctx.mode == "dashboard":
        w = mods["rollup"][1] + "s"
    if kind == "distribution":
        fn = "increase" if ("as_count" in mods or (agg in ("count", "sum") and "as_rate" not in mods)) else "rate"
        inner = f"sum{_by(groups)} ({fn}({_rng(sel, w, ctx)}))"
        if agg.startswith("p"):
            q = float(agg[1:]) / 100
            return PQ(f"histogram_quantile({q:g}, {inner.replace('increase(', 'rate(')})", groups)
        if agg == "avg":
            return PQ(f"histogram_avg({inner.replace('increase(', 'rate(')})", groups)
        if agg == "count":
            return PQ(f"histogram_count({inner})", groups)
        if agg == "sum":
            return PQ(f"histogram_sum({inner})", groups)
        if agg in ("max", "min"):
            ctx.approx(f"`{agg}:` on a distribution approximated with histogram_quantile({1 if agg == 'max' else 0})")
            return PQ(f"histogram_quantile({1 if agg == 'max' else 0}, {inner.replace('increase(', 'rate(')})", groups)
    if kind == "count":
        fn = "rate" if "as_rate" in mods else "increase"
        sp = SPACE.get(agg, "sum")
        if ctx.mode == "monitor" and ctx.time_agg not in (None, "sum", "avg") or (
                ctx.mode == "monitor" and ctx.time_agg == "avg" and fn == "increase"):
            # e.g. max(last_10m): sum:x.as_count() -> max of per-minute counts
            inner = f"{sp}{_by(groups)} ({fn}({_rng(sel, '1m', ctx)}))"
            return PQ(f"{TIME_FN[ctx.time_agg]}(({inner})[{ctx.window}:1m])", groups)
        return PQ(f"{sp}{_by(groups)} ({fn}({_rng(sel, w, ctx)}))", groups)
    # gauge
    sp = SPACE.get(agg, "avg")
    if "rollup" in mods:
        r = mods["rollup"]
        method = r[0] if r else "avg"
        secs = r[1] if len(r) > 1 else None
        if method in TIME_FN and secs:
            return PQ(f"{sp}{_by(groups)} ({TIME_FN[method]}({_rng(sel, secs + 's', ctx)}))", groups)
        ctx.approx(f"`.rollup({', '.join(r)})` approximated")
    if ctx.mode == "monitor" and ctx.time_agg in TIME_FN and ctx.time_agg != "last":
        return PQ(f"{TIME_FN[ctx.time_agg]}(({sp}{_by(groups)} ({_inst(sel, ctx)}))[{ctx.window}:1m])", groups)
    return PQ(f"{sp}{_by(groups)} ({_inst(sel, ctx)})", groups)


def _translate_host(mq, agg, mods, hm, ctx):
    groups = [ctx.mapping.label(g) for g in mq.groups]
    extra = [f'{k}={_q(v)}' if not str(v).startswith("~") else f'{k}=~{_q(v[1:])}'
             for k, v in (hm.get("filters") or {}).items()]
    sp = SPACE.get(agg, "avg")
    note = hm.get("note")
    if note:
        ctx.notes.append(note)
    if "expr" in hm:  # templated ratio etc.
        filt = "".join(", " + m for f in mq.filters for m in
                       ([f.split(".")[0]] if f.startswith("$") else translate_filter(f, ctx)))
        e = (hm["expr"].replace("{,by}", "".join(", " + g for g in groups if g != "host_name"))
             .replace("{by}", ", ".join(groups)).replace("{filters}", filt).replace("{agg}", sp))
        e = e.replace(" by ()", "")
        e = re.sub(r"by \(([^)]*)\)", lambda m: "by (" + ", ".join(dict.fromkeys(x.strip() for x in m.group(1).split(","))) + ")", e)
        return PQ(e, groups)
    sel = selector(hm["otel"], mq.filters, ctx, extra=extra)
    scale = hm.get("scale")
    if hm.get("kind") == "counter":
        e = f"{sp if sp != 'avg' else 'sum'}{_by(groups)} (rate({_rng(sel, ctx.window if ctx.mode == 'monitor' else '$__interval', ctx)}))"
    else:
        e = f"{sp}{_by(groups)} ({_inst(sel, ctx)})"
        if ctx.mode == "monitor" and ctx.time_agg in TIME_FN and ctx.time_agg != "last":
            e = f"{TIME_FN[ctx.time_agg]}(({e})[{ctx.window}:1m])"
    if scale:
        e = f"{scale} * {e}"
    return PQ(e, groups)


def _translate_apm(mq, agg, mods, ctx):
    """trace.<op>.hits / .errors / trace.<op> (latency distribution) -> SPAN_COUNT_METRIC / SPAN_LATENCY_METRIC"""
    m = re.match(r"^trace\.(.+?)(\.(hits|errors|duration|apdex|hits\.by_http_status|errors\.by_http_status))?$", mq.metric)
    op, suffix = m.group(1), (m.group(3) or "")
    kind_filter = ctx.mapping.apm_span_kind(op)
    groups = [ctx.mapping.label(g, "apm") for g in mq.groups]
    extra = [f'otel_span_kind="{kind_filter}"'] if kind_filter else []
    w = ctx.window
    if suffix in ("hits", "errors", "hits.by_http_status", "errors.by_http_status"):
        if suffix.startswith("errors"):
            extra.append('otel_span_status_code="ERROR"')
        sel = selector(SPAN_COUNT_METRIC, mq.filters, ctx, "apm", extra)
        fn = "rate" if "as_rate" in mods else "increase"
        sp = SPACE.get(agg, "sum")
        return PQ(f"{sp}{_by(groups)} ({fn}({_rng(sel, w, ctx)}))", groups)
    if suffix in ("", "duration"):
        if suffix == "duration":
            ctx.approx("`trace.*.duration` (total time) approximated as average span duration")
            agg = "avg"
        sel = selector(SPAN_LATENCY_METRIC, mq.filters, ctx, "apm", extra)
        inner = f"sum{_by(groups)} (rate({_rng(sel, w, ctx)}))"
        if agg.startswith("p"):
            return PQ(f"histogram_quantile({float(agg[1:]) / 100:g}, {inner})", groups)
        if agg == "avg":
            return PQ(f"histogram_avg({inner})", groups)
        if agg in ("max", "min"):
            ctx.approx(f"`{agg}:` latency approximated with histogram_quantile")
            return PQ(f"histogram_quantile({1 if agg == 'max' else 0}, {inner})", groups)
        return PQ(f"histogram_count({inner})", groups)
    raise Untranslatable(f"APM metric `{mq.metric}` ({suffix}) has no Dash0 equivalent")


OFFSETS = {"hour_before": "1h", "day_before": "1d", "week_before": "1w", "month_before": "4w"}
PASSTHRU = {"abs": "abs", "log2": "log2", "log10": "log10", "ceil": "ceil", "floor": "floor", "round": "round",
            "sqrt": "sqrt", "exp": "exp"}
SMOOTHERS = {"ewma_3", "ewma_5", "ewma_10", "ewma_20", "median_3", "median_5", "median_7", "median_9",
             "autosmooth", "trend_line", "piecewise_constant"}
UNSUPPORTED = {"anomalies", "forecast", "outliers", "robust_trend"}


def translate(node, ctx: Ctx) -> PQ:
    if isinstance(node, MQ):
        return translate_mq(node, ctx)
    if isinstance(node, Num):
        return PQ(node.value, [], scalar=True)
    if isinstance(node, Ref):
        if node.name not in ctx.refs:
            raise TranslationError(f"unknown query reference `{node.name}`")
        return translate(ctx.refs[node.name], ctx)
    if isinstance(node, Neg):
        p = translate(node.expr, ctx)
        return PQ(f"-({p.expr})", p.groups, p.scalar)
    if isinstance(node, Bin):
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


def _translate_call(node: Call, ctx: Ctx) -> PQ:
    n, args = node.name, node.args
    if n in ("top", "bottom") or re.match(r"^(top|bottom)\d+", n):
        inner = translate(args[0], ctx)
        k = args[1].value if len(args) > 1 and isinstance(args[1], Num) else (re.sub(r"\D", "", n) or "10")
        direction = args[3].value if len(args) > 3 and isinstance(args[3], Str) else ("asc" if n.startswith("bottom") else "desc")
        fn = "bottomk" if direction == "asc" else "topk"
        return PQ(f"{fn}({k}, {inner.expr})", inner.groups)
    if n in OFFSETS or n == "timeshift":
        prev = ctx.offset
        if n == "timeshift":
            secs = abs(int(float(args[1].value if isinstance(args[1], Num) else args[1].expr.value)))
            ctx.offset = f"{secs}s"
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
        return PQ(f"{PASSTHRU[n]}({p.expr})", p.groups)
    if n in ("clamp_min", "clamp_max"):
        p = translate(args[0], ctx)
        return PQ(f"{n}({p.expr}, {args[1].value})", p.groups)
    if n == "default_zero":
        p = translate(args[0], ctx)
        if p.groups:
            ctx.approx("`default_zero()` on a grouped query dropped: a group with no data has no series in "
                       "Dash0 instead of 0")
            return p
        return PQ(f"({p.expr}) or vector(0)", p.groups)
    if n in ("diff", "derivative"):
        p = translate(args[0], ctx)
        ctx.approx(f"`{n}()` approximated with deriv() over a 5m subquery")
        return PQ(f"deriv(({p.expr})[5m:1m])", p.groups)
    if n == "cumsum":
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
    return translate(args[0], ctx) if args else PQ("vector(0)", [])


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
