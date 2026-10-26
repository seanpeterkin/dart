"""The subset of Sentry's search syntax (detector `query`, widget `conditions`) that maps to attribute filters.

parse_search returns the terms of a query that is a plain AND of filters. Anything outside the subset
(comparisons, aggregate filters, regex, `is:`, an OR that is not a value list, unbalanced input) makes
the whole query manual with one specific note; no partial term list is ever returned.
"""
import re
from dataclasses import dataclass
from typing import List, Optional, Tuple

TRANSLATED, MANUAL = "translated", "manual"
_COMPARISON = re.compile(r"^(>=|<=|!=|>|<|=)")
_TAG = re.compile(r"^tags\[([^\],]+)(,[^\]]*)?\]$")
_RELATIVE_DATE = re.compile(r"^[+-]\d+(\.\d+)?(s|m|h|d|w|min|mins|minutes?|hrs?|hours?|days?|wks?|weeks?)$")


@dataclass(frozen=True)
class Term:
    key: Optional[str]           # None for free text
    op: str                      # "is" | "is_not" | "exists" | "not_exists" | "text"
    values: Tuple[str, ...]


@dataclass
class SearchResult:
    terms: Optional[List[Term]]  # None <=> status == "manual"
    status: str
    notes: List[str]


class _Manual(Exception):
    pass


# ------------------------------------------------------------------ tokens
def _tokens(text):
    """("(" | ")" | "AND" | "OR" | "term", raw) tokens; quotes and brackets kept inside terms."""
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
            continue
        if c in "()":
            out.append((c, c))
            i += 1
            continue
        start, in_q, brackets, parens = i, False, 0, 0
        while i < n:
            c = text[i]
            if in_q:
                if c == "\\":
                    i += 1
                elif c == '"':
                    in_q = False
            elif c == '"':
                in_q = True
            elif c == "[":
                brackets += 1
            elif c == "]":
                brackets -= 1
                if brackets < 0:
                    raise _Manual(f"unbalanced `]` in `{text}`")
            elif c == "(":
                parens += 1
            elif c == ")":
                if parens == 0:
                    break          # closes a group
                parens -= 1
            elif c.isspace() and not brackets and not parens:
                break
            i += 1
        raw = text[start:i]
        if in_q:
            raise _Manual(f"unterminated quote in `{text}`")
        if brackets or parens:
            raise _Manual(f"unbalanced brackets or parentheses in `{raw}`")
        word = raw.upper()
        out.append((word, raw) if word in ("AND", "OR") else ("term", raw))
    return out


# ------------------------------------------------------------------ values
def _split_colon(raw):
    """Index of the first `:` outside quotes and brackets, or -1."""
    in_q, depth = False, 0
    for i, c in enumerate(raw):
        if in_q:
            in_q = c != '"' or raw[i - 1] == "\\"
        elif c == '"':
            in_q = True
        elif c in "[(":
            depth += 1
        elif c in "])":
            depth -= 1
        elif c == ":" and depth == 0:
            return i
    return -1


def _unquote(v, raw):
    if v.startswith('"'):
        if len(v) < 2 or not v.endswith('"'):
            raise _Manual(f"malformed quoted value in `{raw}`")
        v = re.sub(r'\\(["\\])', r"\1", v[1:-1])
    return v


def _check_literal_star(v, raw):
    if "\\*" in v:
        raise _Manual(f"literal * (`\\*`) in `{raw}` cannot be expressed in a Dash0 wildcard match")


def _values(v, raw):
    if v.startswith("[") and v.endswith("]"):
        items, buf, in_q = [], "", False
        for i, c in enumerate(v[1:-1]):
            if c == '"' and (i == 0 or v[i] != "\\"):
                in_q = not in_q
            if c == "," and not in_q:
                items.append(buf.strip())
                buf = ""
            else:
                buf += c
        items.append(buf.strip())
        out = []
        for it in items:
            _check_literal_star(it, raw)
            it = _unquote(it, raw)
            if "*" in it:   # quoted or not: Sentry never expands `*` inside an IN list
                raise _Manual(f"`*` inside a list in `{raw}` is a literal in Sentry; not translated")
            if not it:
                raise _Manual(f"empty list item in `{raw}`")
            out.append(it)
        return tuple(out)
    _check_literal_star(v, raw)
    if not v.startswith('"') and _COMPARISON.match(v):
        raise _Manual(f"comparison filter `{raw}` (per-event numeric, duration, size or date) "
                      "has no Dash0 metric equivalent")
    if not v.startswith('"') and _RELATIVE_DATE.match(v):
        raise _Manual(f"relative date filter `{raw}` has no Dash0 metric equivalent")
    if v.startswith("//") and v.endswith("//") and len(v) >= 4:
        raise _Manual(f"regex filter `{raw}` not translated (anchoring and regex flavour unverified)")
    v = _unquote(v, raw)
    if v == "":
        raise _Manual(f"empty value in `{raw}` (Sentry empty-value semantics unverified)")
    return (v,)


def _term(raw):
    neg = raw.startswith("!")
    body = raw[1:] if neg else raw
    at = _split_colon(body)
    if at < 0:
        if neg:
            raise _Manual(f"negated free text `{raw}` not supported")
        _check_literal_star(body, raw)
        text = _unquote(body, raw)
        if not text:
            raise _Manual(f"empty free text in `{raw}`")
        return Term(None, "text", (text,))
    key, value = body[:at], body[at + 1:]
    if not key:
        raise _Manual(f"filter without a key: `{raw}`")
    if key.endswith(")") and "(" in key:
        raise _Manual(f"aggregate filter `{raw}` is not supported (filters apply per event in Dash0)")
    if key == "is":
        raise _Manual(f"`is:` filter `{raw}` is Sentry issue state; Dash0 has no equivalent")
    if key == "has":
        vals = _values(value, raw)
        if len(vals) != 1 or "*" in vals[0]:
            raise _Manual(f"`has:` with a list or wildcard in `{raw}` is not supported")
        return Term(_tag_key(vals[0]), "not_exists" if neg else "exists", ())
    return Term(_tag_key(key), "is_not" if neg else "is", _values(value, raw))


def _tag_key(key):
    """`tags[k]` -> `k`; typed tags (`tags[k,number]`) are manual."""
    m = _TAG.match(key)
    if not m:
        return key
    if m.group(2):
        raise _Manual(f"typed tag `{key}` is not supported")
    return m.group(1).strip()


# ------------------------------------------------------------------ boolean structure
def _or(items, text):
    """Merge the alternatives of an OR into one term: same key, both positive, values unioned."""
    if any(len(alt) != 1 for alt in items):
        raise _Manual(f"OR combining more than one filter per side in `{text}` is not supported")
    terms = [alt[0] for alt in items]
    first = terms[0]
    if first.op != "is" or first.key is None or any(t.key != first.key or t.op != first.op for t in terms):
        raise _Manual(f"OR across different keys or negations in `{text}` is not supported")
    return [Term(first.key, "is", tuple(dict.fromkeys(v for t in terms for v in t.values)))]


def _parse(tokens, text):
    pos = 0

    def expr(depth):
        nonlocal pos
        alts = [conj(depth)]
        while pos < len(tokens) and tokens[pos][0] == "OR":
            pos += 1
            alts.append(conj(depth))
        return alts[0] if len(alts) == 1 else _or(alts, text)

    def conj(depth):
        nonlocal pos
        out, need = [], True
        while pos < len(tokens):
            kind, raw = tokens[pos]
            if kind == "OR" or (kind == ")" and depth):
                break
            if kind == ")":
                raise _Manual(f"unbalanced `)` in `{text}`")
            if kind == "AND":
                if need:
                    raise _Manual(f"dangling AND in `{text}`")
                pos += 1
                need = True
                continue
            pos += 1
            if kind == "(":
                out += expr(depth + 1)
                if pos >= len(tokens) or tokens[pos][0] != ")":
                    raise _Manual(f"unbalanced `(` in `{text}`")
                pos += 1
            else:
                out.append(_term(raw))
            need = False
        if need:
            raise _Manual(f"dangling operator or empty group in `{text}`")
        return out

    terms = expr(0)
    if pos != len(tokens):
        raise _Manual(f"unbalanced `)` in `{text}`")
    return terms


def parse_search(text) -> SearchResult:
    if not (text or "").strip():
        return SearchResult([], TRANSLATED, [])
    try:
        return SearchResult(_parse(_tokens(text), text), TRANSLATED, [])
    except _Manual as e:
        return SearchResult(None, MANUAL, [str(e)])
