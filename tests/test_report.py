"""The Markdown migration report: channel table header and each alert's channels."""
import os
import tempfile
import unittest

from dart.core import report
from dart.core.model import SourceInfo

SENTRY = SourceInfo("sentry", "Sentry", "Sentry alerts")
SLACK = {"id": "slack-1-ops", "display": "Slack #ops (integration 1)", "type": "slack", "target": "ops"}
EMAIL = {"id": "jane@example.com", "display": "jane@example.com", "type": "email_v2", "target": "jane@example.com"}


def _alert(name, channels, promql="up > $__threshold", file="rule.yaml", status="translated"):
    entry = {"name": name, "type": "metric_issue", "query": "count()", "status": status, "notes": ["a note"],
             "promql": promql, "channels": channels}
    if file:   # the writer sets `file` exactly when the entry has a Dash0 document
        entry["file"] = file
    return entry


def _markdown(alerts, channels):
    with tempfile.TemporaryDirectory() as tmp:
        report.write(tmp, SENTRY, [], alerts, channels)
        with open(os.path.join(tmp, "migration-report.md")) as f:
            return f.read().splitlines()


class ReportChannelsTest(unittest.TestCase):
    def test_channel_table_header_names_no_source(self):
        lines = _markdown([], {"slack_1_ops": SLACK})
        self.assertIn("| Channel | Dash0 channel type | Terraform key |", lines)
        self.assertFalse([ln for ln in lines if "handle" in ln], lines)

    def test_each_alert_lists_its_channels_after_the_dash0_query(self):
        lines = _markdown([_alert("Routed", [SLACK, EMAIL])], {"slack_1_ops": SLACK, "jane": EMAIL})
        at = lines.index("### ✅ Routed")
        self.assertEqual(lines[at + 2:at + 5], [
            "Dash0: `up > $__threshold`  ",   # two trailing spaces: a Markdown line break before the channels
            "Channels: `Slack #ops (integration 1)`, `jane@example.com`",
            "- a note"])

    def test_alert_without_a_query_lists_its_channels_after_the_source_line(self):
        lines = _markdown([_alert("Issue alert", [EMAIL], promql=None)], {"jane": EMAIL})
        at = lines.index("### ✅ Issue alert")
        self.assertEqual(lines[at + 1:at + 3], ["Sentry (metric_issue): `count()`  ",
                                                "Channels: `jane@example.com`"])

    def test_entry_without_a_rule_says_its_channels_are_not_wired(self):
        lines = _markdown([_alert("Issue alert", [SLACK, EMAIL], promql=None, file=None, status="manual")],
                          {"slack_1_ops": SLACK, "jane": EMAIL})
        at = lines.index("### 🔴 Issue alert")
        self.assertEqual(lines[at + 1:at + 3], [
            "Sentry (metric_issue): `count()`  ",
            "Would route to: `Slack #ops (integration 1)`, `jane@example.com` (no Dash0 rule created)"])
        self.assertFalse([ln for ln in lines if ln.startswith("Channels:")])

    def test_manual_entry_with_a_placeholder_rule_keeps_channels(self):
        lines = _markdown([_alert("Placeholder", [EMAIL], status="manual")], {"jane": EMAIL})
        at = lines.index("### 🔴 Placeholder")
        self.assertEqual(lines[at + 3], "Channels: `jane@example.com`")

    def test_alert_without_channels_has_no_channels_line(self):
        lines = _markdown([_alert("Unrouted", [])], {})
        at = lines.index("### ✅ Unrouted")
        self.assertEqual(lines[at + 2:at + 4], ["Dash0: `up > $__threshold` ", "- a note"])
        self.assertFalse([ln for ln in lines if ln.startswith("Channels:")])


if __name__ == "__main__":
    unittest.main()
