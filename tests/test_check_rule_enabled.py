"""check_rule(enabled=...) keeps a deliberately disabled rule disabled without review text. seanpeterkin/dart#14."""
import unittest

from dart.core import assets
from dart.core.model import SourceInfo

SRC = SourceInfo(key="test", display="Test")


def rule(**kw):
    doc, _ = assets.check_rule(SRC, "r", "r", "up > $__threshold", "s", "desc", "1", **kw)
    return doc["spec"]["groups"][0]["rules"][0]["annotations"]


class CheckRuleEnabledTest(unittest.TestCase):
    def test_disabled_without_review_text(self):
        a = rule(enabled=False)
        self.assertEqual(a["dash0-enabled"], "false")
        self.assertEqual(a["description"], "desc")
        self.assertFalse(a["description"].startswith("[MIGRATION"))

    def test_default_is_enabled(self):
        self.assertEqual(rule()["dash0-enabled"], "true")
        self.assertEqual(rule(enabled=True)["dash0-enabled"], "true")

    def test_review_notes_still_disable(self):
        a = rule(review_notes=["x"], enabled=True)
        self.assertEqual(a["dash0-enabled"], "false")
        self.assertTrue(a["description"].startswith("[MIGRATION"))


if __name__ == "__main__":
    unittest.main()
