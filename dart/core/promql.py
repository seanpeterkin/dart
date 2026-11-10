"""PromQL string helpers shared by every source."""
import re

_SEL_ESC = re.compile(r'(["\\])')


def quote(value):
    """A PromQL double-quoted string literal."""
    return '"' + _SEL_ESC.sub(r"\\\1", value) + '"'


def wildcard_regex(value):
    """A `*` / `?` wildcard pattern as an RE2 regex, escaping only what RE2 treats as special.

    Python's re.escape is not used: it emits escapes such as `\\ ` that PromQL strings reject."""
    return re.sub(r"([.+()\[\]{}|^$\\])", r"\\\1", value).replace("*", ".*").replace("?", ".")


def anchored(rx):
    """`rx` matching a whole label value. Dash0 matches `=~` and `!~` unanchored (`service_name=~"check"`
    also matches `checkout`; checked live 2026-11-09), where Prometheus anchors them, so every regex DART
    emits is wrapped in `^(?:...)$`. A leading `(?i)` stays in front (`(?i)^(?:web)$`), the one place both
    RE2 and Python accept it. Idempotent."""
    flags, body = ("(?i)", rx[4:]) if rx.startswith("(?i)") else ("", rx)
    return rx if body.startswith("^(?:") and body.endswith(")$") else f"{flags}^(?:{body})$"


_REGEX_MATCHER = re.compile(r'(=~|!~)(\s*)"((?:[^"\\]|\\.)*)"')


def anchor_regexes(expr):
    """`expr` with every `=~"..."` / `!~"..."` literal anchored, for PromQL written by hand (mapping templates)."""
    return _REGEX_MATCHER.sub(lambda m: f'{m.group(1)}{m.group(2)}"{anchored(m.group(3))}"', expr)


def matches_any_value(value):
    """True for a wildcard that every value matches (`*`, `**`): a filter on it only asks that the label exists."""
    return bool(value) and not value.strip("*")


def exists_matcher(label, negate=False):
    """`label!=""` (has the label) or, negated, `label=""`. A missing label reads as "" in PromQL, so
    `=~".*"` would match series without the label and `!~".*"` would match nothing."""
    return f'{label}{"=" if negate else "!="}""'


def to_label(attr):
    """OTel attribute key -> Dash0 PromQL label name (`service.name` -> `service_name`)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", attr)


_BINDS_LOOSER = re.compile(r"(?<![\w.])(or|and|unless)(?![\w.])|==|!=|<=|>=|(?<![=!~])<|>")


def _top_level(expr):
    """`expr` with everything inside (), {}, [] and string literals blanked out."""
    out, depth, quote_ch = [], 0, None
    for ch in expr:
        if quote_ch:
            out.append(" ")
            if ch == quote_ch:
                quote_ch = None
            continue
        if ch in "\"'`":
            quote_ch = ch
            out.append(" ")
        elif ch in "([{":
            depth += 1
            out.append(" ")
        elif ch in ")]}":
            depth -= 1
            out.append(" ")
        else:
            out.append(ch if depth == 0 else " ")
    return "".join(out)


def with_threshold(expr, cmp, threshold="$__threshold"):
    """`expr <cmp> threshold`, with the comparison applying to the whole expression.

    In PromQL a comparison binds tighter than `or` / `and` / `unless`, so `a or vector(0) < 1` means
    `a or (vector(0) < 1)` and returns `a` whatever the threshold. An expression with a top-level set
    operator or comparison is therefore wrapped in parentheses; anything else is left as it is."""
    if _BINDS_LOOSER.search(_top_level(expr)):
        expr = f"({expr})"
    return f"{expr} {cmp} {threshold}"
