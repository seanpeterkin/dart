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


def to_label(attr):
    """OTel attribute key -> Dash0 PromQL label name (`service.name` -> `service_name`)."""
    return re.sub(r"[^A-Za-z0-9_]", "_", attr)
