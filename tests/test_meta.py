"""Checks on the test suite itself."""
import ast
import os
import unittest

HERE = os.path.dirname(os.path.abspath(__file__))


def _called_names(fn):
    for node in ast.walk(fn):
        if isinstance(node, ast.Call):
            f = node.func
            yield f.attr if isinstance(f, ast.Attribute) else getattr(f, "id", "")


def _direct_assert(fn):
    return any(isinstance(n, ast.Assert) for n in ast.walk(fn)) or \
        any(name.startswith(("assert", "fail")) for name in _called_names(fn))


def _asserting(functions):
    """Names of the functions that assert, directly or through a helper in the same module."""
    yes = {name for name, fn in functions.items() if _direct_assert(fn)}
    changed = True
    while changed:
        changed = False
        for name, fn in functions.items():
            if name not in yes and any(c in yes for c in _called_names(fn)):
                yes.add(name)
                changed = True
    return yes


def _is_testcase(cls):
    return any((b.attr if isinstance(b, ast.Attribute) else getattr(b, "id", "")).endswith(("TestCase", "Test"))
               for b in cls.bases)


class EveryTestAssertsTest(unittest.TestCase):
    def test_every_test_function_asserts(self):
        empty = []
        for name in sorted(os.listdir(HERE)):
            if not (name.startswith("test_") and name.endswith(".py")):
                continue
            with open(os.path.join(HERE, name)) as f:
                tree = ast.parse(f.read())
            functions = {n.name: n for n in ast.walk(tree) if isinstance(n, (ast.FunctionDef, ast.AsyncFunctionDef))}
            asserting = _asserting(functions)
            for cls in (n for n in ast.walk(tree) if isinstance(n, ast.ClassDef) and _is_testcase(n)):
                for fn in cls.body:
                    if isinstance(fn, ast.FunctionDef) and fn.name.startswith("test_") and fn.name not in asserting:
                        empty.append(f"{name}:{fn.lineno} {fn.name}")
        self.assertEqual(empty, [], "these tests assert nothing, so they cannot fail")


if __name__ == "__main__":
    unittest.main()
