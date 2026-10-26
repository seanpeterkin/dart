"""Sentry search grammar subset (dart.sources.sentry.search). seanpeterkin/dart#14, phase B."""
import unittest

from dart.sources.sentry.search import Term, parse_search


class ParseSearchTest(unittest.TestCase):
    def ok(self, text):
        r = parse_search(text)
        self.assertEqual(r.status, "translated", (text, r.notes))
        self.assertEqual(r.notes, [], text)
        return r.terms

    def manual(self, text):
        r = parse_search(text)
        self.assertEqual(r.status, "manual", text)
        self.assertIsNone(r.terms, text)
        self.assertEqual(len(r.notes), 1, text)
        return r.notes[0]

    def test_empty(self):
        self.assertEqual(self.ok(""), [])
        self.assertEqual(self.ok("  "), [])

    def test_key_value_and_negation(self):
        self.assertEqual(self.ok("environment:prod !span.op:db"),
                         [Term("environment", "is", ("prod",)), Term("span.op", "is_not", ("db",))])

    def test_quoted_value(self):
        self.assertEqual(self.ok('transaction:"GET /api/x"'), [Term("transaction", "is", ("GET /api/x",))])
        self.assertEqual(self.ok(r'k:"say \"hi\""'), [Term("k", "is", ('say "hi"',))])

    def test_lists(self):
        self.assertEqual(self.ok('http.method:[GET, "POST"]'), [Term("http.method", "is", ("GET", "POST"))])
        self.assertEqual(self.ok("!env:[a,b]"), [Term("env", "is_not", ("a", "b"))])

    def test_wildcards(self):
        self.assertEqual(self.ok("span.description:*select*"), [Term("span.description", "is", ("*select*",))])
        self.assertIn("literal *", self.manual(r"a:foo\*"))
        # Sentry does not expand `*` inside an IN list
        self.assertIn("list", self.manual("env:[a*,b]"))

    def test_has(self):
        self.assertEqual(self.ok("has:http.route"), [Term("http.route", "exists", ())])
        self.assertEqual(self.ok("!has:x"), [Term("x", "not_exists", ())])

    def test_or_same_key_merges(self):
        self.assertEqual(self.ok("env:a OR env:b"), [Term("env", "is", ("a", "b"))])
        self.assertEqual(self.ok("env:a or env:b"), [Term("env", "is", ("a", "b"))])
        self.assertEqual(self.ok("env:a OR env:b OR env:c"), [Term("env", "is", ("a", "b", "c"))])
        self.assertEqual(self.ok("(env:a OR env:b) span.op:db"),
                         [Term("env", "is", ("a", "b")), Term("span.op", "is", ("db",))])
        self.assertEqual(self.ok("(env:a AND span.op:db) x:1"),
                         [Term("env", "is", ("a",)), Term("span.op", "is", ("db",)), Term("x", "is", ("1",))])
        self.assertEqual(self.ok("env:a AND x:1"), [Term("env", "is", ("a",)), Term("x", "is", ("1",))])

    def test_or_that_cannot_merge_is_manual(self):
        n1 = self.manual("env:a OR span.op:db")
        self.assertIn("OR", n1)
        self.manual("a:1 AND b:2 OR c:3")       # AND binds tighter: (a AND b) OR c
        self.manual("env:a OR !env:b")
        # !a OR !b is "not both", which is not is_not [a, b]
        self.manual("!env:a OR !env:b")
        self.manual("OR env:a")
        self.manual("env:a AND")

    def test_or_inside_quotes_is_literal(self):
        self.assertEqual(self.ok('message:"a OR b"'), [Term("message", "is", ("a OR b",))])

    def test_unsupported_shapes_each_have_a_distinct_note(self):
        notes = [self.manual(t) for t in (
            "span.duration:>5s", "count():>10", "message://time.*out//", "is:unresolved",
            "tags[n,number]:>5", 'key:""')]
        self.assertEqual(len(set(notes)), len(notes), notes)

    def test_explicit_tag(self):
        self.assertEqual(self.ok("tags[foo]:bar"), [Term("foo", "is", ("bar",))])

    def test_free_text(self):
        self.assertEqual(self.ok("timeout"), [Term(None, "text", ("timeout",))])
        self.assertEqual(self.ok('env:a "conn reset"'),
                         [Term("env", "is", ("a",)), Term(None, "text", ("conn reset",))])

    def test_unbalanced_is_manual_and_returns_nothing(self):
        for t in ('env:"unterminated', r'env:"a\"', "(env:a", "env:a)", "env:[a, b", "x:1 (env:a"):
            self.manual(t)


class ReviewFixesTest(unittest.TestCase):
    """PR #20 review: items 1, 2 (relative dates) and 7."""

    def manual(self, text):
        r = parse_search(text)
        self.assertEqual((r.status, r.terms), ("manual", None), text)
        return r.notes[0]

    def test_quoted_star_in_list_is_manual(self):
        self.manual('env:["a*",b]')
        self.manual('foo:[a,"*x"]')
        self.manual('environment:["prod*",dev]')

    def test_relative_date_is_manual(self):
        self.manual("timestamp:-24h")
        self.manual("foo:+7d")

    def test_escaped_quote_and_colon_in_quoted_free_text(self):
        r = parse_search(r'"a\" b:c"')
        self.assertEqual(r.terms, [Term(None, "text", ('a" b:c',))], r.notes)

    def test_has_unwraps_explicit_tag(self):
        self.assertEqual(parse_search("has:tags[foo]").terms, [Term("foo", "exists", ())])
        self.assertEqual(parse_search("!has:tags[foo]").terms, [Term("foo", "not_exists", ())])
        self.manual("has:tags[foo,number]")


if __name__ == "__main__":
    unittest.main()
