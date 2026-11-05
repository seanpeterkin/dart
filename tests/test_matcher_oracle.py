"""Every translated Datadog scope selects the same series as Datadog would (#42 P1-9).

A tiny evaluator for Datadog scope terms and one for PromQL label matchers (= != =~ !~, a missing
label reads as "") are run over generated tag sets; any series where they disagree is a bug, such as
a negation that matches every series or a regex that is not anchored or escaped.
"""
import fnmatch
import itertools
import json
import re
import unittest

from dart.sources.datadog import ddquery as dq
from dart.sources.datadog.mapping import Mapping

CTX = dq.Ctx(mapping=Mapping())
_TERM = re.compile(r"^(?P<neg>!?)(?:(?P<k1>[\w.\-/]+)\s+(?P<notin>NOT\s+)?IN\s*\((?P<inlist>[^)]*)\)"
                   r"|(?P<k2>[\w.\-/]+):\((?P<orlist>[^)]*)\)|(?P<k3>[\w.\-/]+):(?P<v>.+))$")
_MATCHER = re.compile(r'^(?P<label>\w+)(?P<op>=~|!~|!=|=)(?P<value>"(?:[^"\\]|\\.)*")$')

SCOPES = [
    "service:web", "!service:web", "env:prod", "!env:prod",
    "host:canary-*", "!host:canary-*", "team:*pay*", "!team:*pay*",
    "role:(web OR api)", "!role:(web OR api)", "role IN (web, api)", "role NOT IN (web, api)",
    "version:v1.2", "version IN (v1.2, v2+)", "env:prod AND (role:web OR role:api)",
    "env:prod AND NOT (role:web OR role:api)", "env:prod OR env:staging", "env:prod,!host:canary-*",
    # `*` alone means "has the tag"; a missing label reads as "" in PromQL, so `=~".*"` would match all
    "team:*", "!team:*", "NOT team:*", "team:**", "team IN (*)", "team IN (web, *)", "NOT team IN (*)",
    "team NOT IN (*, web)", "team:(* OR web)", "NOT team:(* OR web)", "env:prod,team:*", "env:prod,!team:*",
]
VALUES = ["web", "api", "prod", "staging", "prodx", "canary-1", "canary", "xcanary-1", "payments", "pay",
          "v1.2", "v1x2", "v2+", "v2", None]


def dd_term(term):
    """-> (key, values, negated) for one term of split_filters()."""
    m = _TERM.match(term)
    if not m:
        raise AssertionError(f"oracle cannot read term {term!r}")
    if m.group("k1"):
        return m.group("k1"), [v.strip() for v in m.group("inlist").split(",")], bool(m.group("notin")) ^ bool(m.group("neg"))
    if m.group("k2"):
        return m.group("k2"), [v.strip() for v in re.split(r"\s+OR\s+", m.group("orlist"))], bool(m.group("neg"))
    return m.group("k3"), [m.group("v")], bool(m.group("neg"))


def dd_matches(terms, tags):
    for key, values, neg in terms:
        have = tags.get(key)
        hit = have is not None and any(fnmatch.fnmatchcase(have.lower(), v.lower()) for v in values)
        if hit == neg:
            return False
    return True


def prom_matches(matchers, labels):
    for m in matchers:
        p = _MATCHER.match(m)
        if not p:
            raise AssertionError(f"oracle cannot read matcher {m!r}")
        have, want = labels.get(p.group("label"), ""), json.loads(p.group("value"))
        op = p.group("op")
        ok = (have == want) if op in ("=", "!=") else bool(re.fullmatch(want, have))
        if ok == (op in ("!=", "!~")):
            return False
    return True


def label_of(key):
    return re.match(r"\w+", dq.translate_filter(f"{key}:x", CTX)[0]).group(0)


class MatcherOracleTest(unittest.TestCase):
    def test_translated_scopes_select_what_datadog_selects(self):
        for scope in SCOPES:
            with self.subTest(scope=scope):
                terms_raw = dq.split_filters(scope)
                terms = [dd_term(t) for t in terms_raw]
                matchers = [m for t in terms_raw for m in dq.translate_filter(t, CTX)]
                keys = sorted({k for k, _, _ in terms})
                wrong = []
                for combo in itertools.product(VALUES, repeat=len(keys)):
                    tags = {keys[i]: v for i, v in enumerate(combo) if v is not None}
                    labels = {label_of(k): v for k, v in tags.items()}
                    if dd_matches(terms, tags) != prom_matches(matchers, labels):
                        wrong.append(tags)
                self.assertEqual(wrong[:5], [], f"{scope} -> {matchers}: {len(wrong)} tag sets disagree")


if __name__ == "__main__":
    unittest.main()
