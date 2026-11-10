"""Sentry detectors -> Dash0 check rules; every other detector type and every workflow is reported.

seanpeterkin/dart#14, phase C1. Unit tests drive detectors.convert_detector; convert-level tests run the
source over a temporary copy of tests/fixtures/sentry.
"""
import argparse
import contextlib
import copy
import io
import json
import os
import random
import shutil
import tempfile
import unittest
from unittest import mock

from dart import cli
from dart.core.model import STATUSES, ConvertResult, SourceError, check_result
from dart.sources import sentry as sentry_pkg
from dart.sources.sentry import SOURCE as SENTRY
from dart.sources.sentry import detectors
from dart.sources.sentry.options import SentryOptions

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sentry")
PROJECTS = [{"id": "1", "slug": "backend"}, {"id": "2", "slug": "web"}]
CTX = detectors.Ctx(SENTRY.info, SentryOptions(), PROJECTS)
DROP = object()   # in det(): remove this key


def c(op, comparison, result):
    return {"type": op, "comparison": comparison, "conditionResult": result}


DEFAULT_CONDS = (c("gt", 1600, 75), c("gt", 250, 50), c("lte", 250, 0))


def _apply(d, over):
    for k, v in (over or {}).items():
        if v is DROP:
            d.pop(k, None)
        else:
            d[k] = v
    return d


def det(conds=DEFAULT_CONDS, snuba=None, config=None, **top):
    sq = _apply({"dataset": "events_analytics_platform", "eventTypes": ["trace_item_span"],
                 "aggregate": "p95(span.duration)", "query": "", "timeWindow": 900, "environment": "prod"}, snuba)
    d = {"id": "9", "projectId": "1", "name": "API p95", "type": "metric_issue", "enabled": True,
         "config": _apply({"detectionType": "static", "comparisonDelta": None}, config),
         "dataSources": [{"type": "snuba_query_subscription", "queryObj": {"snubaQuery": sq}}],
         "conditionGroup": {"logicType": "any", "conditions": [dict(x) for x in conds]}}
    return _apply(d, top)


def convert(d, ctx=CTX):
    return detectors.convert_detector(d, ctx)


def rule(asset):
    return asset.doc["spec"]["groups"][0]["rules"][0]


def notes(asset):
    return " | ".join(asset.report["notes"])


class MetricIssueTest(unittest.TestCase):
    maxDiff = None

    def test_high_critical_medium_degraded_ms_scaled(self):
        kind, a = convert(det())
        self.assertEqual(kind, "check_rules")
        r = rule(a)
        self.assertEqual(r["expr"], 'histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", '
                                    'service_name="backend", deployment_environment_name="prod"}[15m]))) > $__threshold')
        ann = r["annotations"]
        # approximated (sampled spans), so created disabled until someone checks it
        self.assertEqual((ann["dash0-threshold-critical"], ann["dash0-threshold-degraded"], ann["dash0-enabled"]),
                         ("1.6", "0.25", "false" if a.report["status"] == "approximated" else "true"))
        self.assertEqual(a.doc["spec"]["groups"][0]["interval"], "1m0s")
        rep = a.report
        self.assertEqual((rep["type"], rep["id"], a.source_id, rep["status"]),
                         ("metric_issue/static", "9", "9", "approximated"))
        self.assertEqual(rep["query"], "events_analytics_platform: p95(span.duration) | environment:prod over 15m")
        self.assertEqual(rep["promql"], r["expr"])
        for n in ("1600 ms → 1.6 s", "250 ms → 0.25 s", "assumed service.name = project slug `backend`"):
            self.assertIn(n, notes(a))

    def test_non_duration_thresholds_not_scaled(self):
        _, a = convert(det([c("gt", 0.05, 75), c("lte", 0.05, 0)], snuba={"aggregate": "failure_rate()"}))
        self.assertEqual(rule(a)["annotations"]["dash0-threshold-critical"], "0.05")
        self.assertNotIn("→", notes(a))
        _, a = convert(det([c("gt", 50, 75), c("lte", 50, 0)], snuba={"aggregate": "count()"}))
        self.assertEqual(rule(a)["annotations"]["dash0-threshold-critical"], "50")

    def test_below_threshold_count_fills_zero(self):
        _, a = convert(det([c("lt", 10, 75), c("lt", 20, 50), c("gte", 20, 0)],
                           snuba={"aggregate": "count()", "timeWindow": 3600}))
        r = rule(a)
        self.assertEqual(r["expr"], '((sum (increase({otel_metric_name="dash0.spans", service_name="backend", '
                                    'deployment_environment_name="prod"}[1h]))) or vector(0)) < $__threshold')
        self.assertEqual((r["annotations"]["dash0-threshold-critical"], r["annotations"]["dash0-threshold-degraded"]),
                         ("10", "20"))
        _, above = convert(det([c("gt", 20, 75), c("gt", 10, 50), c("lte", 10, 0)],
                               snuba={"aggregate": "count()", "timeWindow": 3600}))
        self.assertNotIn("vector(", rule(above)["expr"])
        _, latency = convert(det([c("lt", 100, 75), c("gte", 100, 0)]))
        self.assertEqual(latency.report["status"], "approximated")
        self.assertNotIn("vector(", rule(latency)["expr"])

    def test_window_is_seconds(self):
        _, a = convert(det(snuba={"timeWindow": 14400}))
        self.assertIn("[4h]", rule(a)["expr"])
        self.assertEqual(a.doc["spec"]["groups"][0]["interval"], "5m0s")
        self.assertIn("evaluation interval raised", notes(a))
        _, a = convert(det(snuba={"timeWindow": 90}))
        self.assertIn("[90s]", rule(a)["expr"])

    def test_priority_fallbacks(self):
        count = {"aggregate": "count()"}
        _, a = convert(det([c("gt", 7, 50), c("lte", 7, 0)], snuba=count))
        ann = rule(a)["annotations"]
        self.assertEqual(ann["dash0-threshold-critical"], "7")
        self.assertNotIn("dash0-threshold-degraded", ann)
        self.assertEqual(a.report["status"], "approximated")
        self.assertIn("MEDIUM", notes(a))
        _, a = convert(det([c("gt", 9, 75), c("gt", 5, 50), c("gt", 3, 25), c("lte", 3, 0)], snuba=count))
        ann = rule(a)["annotations"]
        self.assertEqual((ann["dash0-threshold-critical"], ann["dash0-threshold-degraded"]), ("9", "5"))
        self.assertIn("LOW threshold 3 not carried over", notes(a))
        _, a = convert(det([c("gt", 9, 75), c("gt", 3, 25), c("lte", 3, 0)], snuba=count))
        ann = rule(a)["annotations"]
        self.assertEqual((ann["dash0-threshold-critical"], ann["dash0-threshold-degraded"]), ("9", "3"))
        self.assertIn("LOW threshold 3 becomes the Dash0 degraded threshold", notes(a))
        _, pair = convert(det([c("gt", 9, 75), c("gt", 5, 50), c("lte", 5, 0)], snuba=count))
        self.assertNotIn("threshold 5", notes(pair))   # the HIGH/MEDIUM pair needs no explanation

    def test_refused_inputs_manual_without_doc(self):
        cg = {"logicType": "any", "conditions": [c("gt", 5, 75)]}
        cases = [
            ("mixed operators", det([c("gt", 9, 75), c("lt", 3, 50), c("lte", 3, 0)]), "mixed comparison operators"),
            ("only OK", det([c("lte", 3, 0)]), "no alerting condition"),
            ("eq", det([c("eq", 3, 75), c("ne", 3, 0)]), "condition type `eq`"),
            ("string comparison", det([c("gt", "5", 75), c("lte", 5, 0)]),
             "`conditionGroup.conditions[0].comparison`: threshold '5' is not a finite number"),
            ("bool comparison", det([c("gt", True, 75), c("lte", 5, 0)]),
             "`conditionGroup.conditions[0].comparison`: threshold True is not a finite number"),
            ("inf comparison", det([c("gt", float("inf"), 75), c("lte", 5, 0)]),
             "`conditionGroup.conditions[0].comparison`: threshold inf is not a finite number"),
            ("nan comparison", det([c("gt", 9, 75), c("gt", float("nan"), 50), c("lte", 5, 0)]),
             "`conditionGroup.conditions[1].comparison`: threshold nan is not a finite number"),
            ("aggregate not a string", det(snuba={"aggregate": 5}),
             "`dataSources[0].queryObj.snubaQuery.aggregate` is int, expected a string"),
            ("unhashable priority", det([c("gt", 5, [75])]),
             "`conditionGroup.conditions[0].conditionResult` is list, expected an integer"),
            ("priority 60", det([c("gt", 5, 60), c("lte", 5, 0)]), "priority 60"),
            ("two HIGH", det([c("gt", 5, 75), c("gt", 9, 75), c("lte", 5, 0)]), "two HIGH conditions"),
            ("out of order", det([c("gt", 2, 75), c("gt", 5, 50), c("lte", 2, 0)]), "out of order"),
            ("no conditionGroup", det(conditionGroup=None), "conditions missing from export"),
            ("logic all", det(conditionGroup=dict(cg, logicType="all")), "condition logic `all`"),
            ("timeWindow missing", det(snuba={"timeWindow": DROP}), "timeWindow missing from export"),
            ("timeWindow 0", det(snuba={"timeWindow": 0}), "timeWindow 0 is not a positive number of seconds"),
            ("timeWindow string", det(snuba={"timeWindow": "900"}),
             "timeWindow '900' is not a positive number of seconds"),
            ("detectionType missing", det(config={"detectionType": DROP}), "detectionType missing from export"),
            ("dataSources None", det(dataSources=None), "query missing from export"),
            ("dataSources empty", det(dataSources=[]), "query missing from export"),
            ("snubaQuery missing", det(dataSources=[{"type": "snuba_query_subscription", "queryObj": {}}]),
             "query missing from export"),
        ]
        for label, d, note in cases:
            with self.subTest(label):
                kind, a = convert(d)
                self.assertEqual(kind, "check_rules")
                self.assertIsNone(a.doc)
                self.assertEqual(a.report["status"], "manual")
                self.assertIn(note, notes(a))
        _, no_window = convert(det(snuba={"timeWindow": DROP}))
        _, no_type = convert(det(config={"detectionType": DROP}))
        self.assertNotEqual(no_window.report["notes"], no_type.report["notes"])

    def test_resolve_threshold(self):
        _, a = convert(det([c("gt", 0.05, 75), c("lte", 0.02, 0)], snuba={"aggregate": "failure_rate()"}))
        self.assertIn("resolve threshold 0.02", notes(a))
        _, default = convert(det())
        self.assertNotIn("resolve", notes(default))
        _, none = convert(det([c("gt", 1600, 75), c("gt", 250, 50)]))
        self.assertIn("no resolve condition", notes(none))
        # three levels: LOW is dropped, so Dash0 resolves below MEDIUM, not where Sentry's OK condition sits
        _, three = convert(det([c("gt", 9, 75), c("gt", 5, 50), c("gt", 3, 25), c("lte", 3, 0)],
                               snuba={"aggregate": "count()"}))
        self.assertIn("resolve threshold 3 (lte) not carried over", notes(three))
        _, mirrored = convert(det([c("gt", 9, 75), c("gt", 5, 50), c("gt", 3, 25), c("lte", 5, 0)],
                                  snuba={"aggregate": "count()"}))
        self.assertNotIn("resolve threshold", notes(mirrored))

    def test_enabled_false_and_missing(self):
        _, on = convert(det())
        _, off = convert(det(enabled=False))
        self.assertEqual(rule(off)["annotations"]["dash0-enabled"], "false")
        self.assertFalse(rule(off)["annotations"]["description"].startswith("[MIGRATION: needs review"))
        self.assertIn("disabled in Sentry", notes(off))
        self.assertEqual(off.report["status"], on.report["status"])
        _, missing = convert(det(enabled=DROP))
        self.assertEqual(rule(missing)["annotations"]["dash0-enabled"], "false")
        self.assertIn("enabled state missing from export; created disabled", notes(missing))
        self.assertEqual(missing.report["status"], "approximated")
        _, odd = convert(det(enabled="yes"))
        self.assertEqual(rule(odd)["annotations"]["dash0-enabled"], "false")
        self.assertIn("enabled value 'yes' is not a boolean; created disabled", notes(odd))
        self.assertNotIn("enabled state missing from export; created disabled", notes(odd))
        self.assertEqual(odd.report["status"], "approximated")

    def test_enabled_note_tells_missing_from_not_boolean(self):
        """Like workflows' _disabled(): an absent `enabled` and one of the wrong type are different findings."""
        self.assertEqual(detectors.enabled_note(True), ("translated", None))
        self.assertEqual(detectors.enabled_note(False), ("translated", "disabled in Sentry"))
        self.assertEqual(detectors.enabled_note(None),
                         ("approximated", "enabled state missing from export; created disabled"))
        self.assertEqual(detectors.enabled_note(1),
                         ("approximated", "enabled value 1 is not a boolean; created disabled"))

    def test_dynamic_manual_keeps_base_query(self):
        d = det([{"type": "anomaly_detection", "conditionResult": 75,
                  "comparison": {"sensitivity": "low", "thresholdType": 0}}],
                snuba={"dataset": "events", "eventTypes": ["error"], "aggregate": "count()"},
                config={"detectionType": "dynamic"})
        _, a = convert(d)
        self.assertIsNone(a.doc)
        self.assertEqual((a.report["status"], a.report["type"]), ("manual", "metric_issue/dynamic"))
        self.assertEqual(a.report["promql"],
                         'sum (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception", '
                         'service_name="backend", deployment_environment_name="prod"}[15m]))')
        self.assertIn("sensitivity low", notes(a))
        self.assertIn("above", notes(a))

    def test_percent_compares_ratio_with_stored_threshold(self):
        # Sentry stores percent conditions as 100 +/- X and compares current / earlier * 100 with them
        # (getsentry/sentry incidents/utils/process_update_helpers.py): 140 = 40% higher (Q1 of #14)
        d = det([c("gt", 140, 75), c("gt", 120, 50), c("lte", 120, 0)], snuba={"aggregate": "count()"},
                config={"detectionType": "percent", "comparisonDelta": 3600})
        _, a = convert(d)
        self.assertIsNotNone(a.doc)
        rule = a.doc["spec"]["groups"][0]["rules"][0]
        self.assertEqual(a.report["type"], "metric_issue/percent")
        self.assertTrue(rule["expr"].startswith("100 * ("))
        self.assertIn("[15m] offset 1h", rule["expr"])
        self.assertIn(") > 0) > $__threshold", rule["expr"])   # an earlier value of 0 is skipped, not divided by
        self.assertEqual(rule["annotations"]["dash0-threshold-critical"], "140")
        self.assertEqual(rule["annotations"]["dash0-threshold-degraded"], "120")
        self.assertNotIn(" ms", notes(a))   # percentages are never treated as durations
        self.assertIn("140 = 40% higher", notes(a))

    def test_percent_below_and_missing_delta(self):
        _, below = convert(det([c("lt", 60, 75)], snuba={"aggregate": "count()"},
                               config={"detectionType": "percent", "comparisonDelta": 86400}))
        self.assertIn("offset 24h", below.report["promql"])
        self.assertNotIn("vector(0)", below.report["promql"])   # a ratio is never filled with zero
        self.assertTrue(below.report["promql"].endswith("< $__threshold"))
        _, no_delta = convert(det([c("gt", 110, 75)], config={"detectionType": "percent", "comparisonDelta": DROP}))
        self.assertEqual(no_delta.report["status"], "manual")
        self.assertIsNone(no_delta.doc)
        self.assertIn("comparisonDelta missing", notes(no_delta))

    def test_project_unresolvable(self):
        _, unexported = convert(det(), detectors.Ctx(SENTRY.info, SentryOptions(), None))
        _, unknown = convert(det(projectId="99"))
        for a in (unexported, unknown):
            self.assertIsNone(a.doc)
            self.assertEqual(a.report["status"], "manual")
        self.assertIn("projects.json missing", notes(unexported))
        self.assertIn("project 99 not in projects.json", notes(unknown))

    def test_project_map(self):
        _, a = convert(det(), detectors.Ctx(SENTRY.info, SentryOptions({"backend": "checkout"}), PROJECTS))
        self.assertIn('service_name="checkout"', rule(a)["expr"])
        self.assertIn("from --project-map", notes(a))

    def test_untranslatable_query_manual(self):
        for snuba in ({"dataset": "events", "eventTypes": ["error"], "aggregate": "count_unique(user)"},
                      {"aggregate": "count()", "query": "span.duration:>5s"}):
            with self.subTest(snuba):
                _, a = convert(det([c("gt", 5, 75)], snuba=snuba))
                self.assertIsNone(a.doc)
                self.assertEqual(a.report["status"], "manual")

    def test_missing_dataset_and_aggregate_described(self):
        _, a = convert(det(snuba={"dataset": DROP, "aggregate": None}))
        self.assertEqual(a.report["query"], "(no dataset): (no aggregate) | environment:prod over 15m")

    def test_condition_order_irrelevant(self):
        _, a = convert(det())
        _, b = convert(det(tuple(reversed(DEFAULT_CONDS))))
        self.assertEqual(a.doc, b.doc)
        self.assertEqual(a.report, b.report)


SQ = ("dataSources", 0, "queryObj", "snubaQuery")
# The types the metric converter accepts for each field it reads (None = absent, always accepted: every
# absence has its own note). A value of any other type must give a manual entry, never an exception.
ACCEPTED = {
    ("projectId",): (str, int), ("config",): (dict,), ("config", "detectionType"): (str,),
    ("dataSources",): (list,), ("dataSources", 0): (dict,), ("dataSources", 0, "queryObj"): (dict,), SQ: (dict,),
    SQ + ("dataset",): (str,), SQ + ("eventTypes",): (list,), SQ + ("aggregate",): (str,), SQ + ("query",): (str,),
    SQ + ("environment",): (str,),
    ("conditionGroup",): (dict,), ("conditionGroup", "logicType"): (str,), ("conditionGroup", "conditions"): (list,),
    ("conditionGroup", "conditions", 0): (dict,), ("conditionGroup", "conditions", 0, "type"): (str,),
    ("conditionGroup", "conditions", 0, "conditionResult"): (int,), ("conditionGroup", "conditions", 1): (dict,),
    ("conditionGroup", "conditions", 1, "conditionResult"): (int,),
}
# read too, but every value is tolerated (shown, or reported with its own note)
TOLERATED = [("type",), ("id",), ("name",), ("description",), ("enabled",), ("config", "comparisonDelta"),
             SQ + ("timeWindow",), ("conditionGroup", "conditions", 0, "comparison"),
             ("conditionGroup", "conditions", 1, "comparison"), ("conditionGroup", "conditions", 1, "type")]
WRONG = [None, 0, 7, -1, True, False, 1.5, float("nan"), float("inf"), float("-inf"), "", "s", [], [1], ["x"], [[1]],
         {}, {"a": 1}, {"a": [1]}]


def _set(d, path, value):
    for k in path[:-1]:
        d = d[k]
    d[path[-1]] = value


def _accepted(value, kinds):
    return value is None or (isinstance(value, kinds) and not isinstance(value, bool)
                             and not (isinstance(value, float) and value != value))


class MalformedDetectorTest(unittest.TestCase):
    """Every field the metric converter reads, set to every wrong type: an entry, never an exception."""

    def test_every_field_every_type(self):
        base = det([c("gt", 9, 75), c("lte", 9, 0)], snuba={"aggregate": "count()"})
        for detection in ("static", "dynamic", "percent"):
            for path in list(ACCEPTED) + TOLERATED:
                for value in WRONG:
                    d = copy.deepcopy(base)
                    d["config"].update(detectionType=detection, comparisonDelta=3600)
                    _set(d, path, value)
                    try:
                        kind, a = convert(d)
                        result = ConvertResult()
                        getattr(result, kind).append(a)
                        check_result(result)
                    except Exception as e:   # noqa: BLE001 - any exception is the failure being tested
                        self.fail(f"{detection} {path}={value!r}: {type(e).__name__}: {e}")
                    self.assertIn(a.report["status"], STATUSES)
                    self.assertEqual(a.doc is None, a.report["status"] == "manual", (detection, path, value))
                    if path in ACCEPTED and not _accepted(value, ACCEPTED[path]):
                        self.assertEqual(a.report["status"], "manual", (detection, path, value))
                        self.assertIn(f"`{_dotted(path)}`", notes(a), (detection, path, value))

    def test_every_accepted_alternative_still_converts(self):
        """The shape check must not be stricter than the contract: each accepted alternative gives a rule."""
        count = {"aggregate": "count()"}
        variants = [
            ("projectId string", det(snuba=count, projectId="1")),
            ("projectId integer", det(snuba=count, projectId=1)),
            ("integer thresholds", det([c("gt", 9, 75), c("lte", 9, 0)], snuba=count)),
            ("float thresholds", det([c("gt", 9.5, 75), c("gt", 2.25, 50), c("lte", 2.25, 0)], snuba=count)),
            ("eventTypes list", det(snuba=dict(count, eventTypes=["trace_item_span"]))),
            ("eventTypes null (transactions)", det(snuba=dict(count, dataset="transactions", eventTypes=None))),
            ("eventTypes absent (transactions)", det(snuba=dict(count, dataset="transactions", eventTypes=DROP))),
            ("environment string", det(snuba=dict(count, environment="prod"))),
            ("environment null", det(snuba=dict(count, environment=None))),
            ("environment absent", det(snuba=dict(count, environment=DROP))),
            ("query empty", det(snuba=dict(count, query=""))),
            ("query filter", det(snuba=dict(count, query="http.method:GET"))),
            ("comparisonDelta null", det(snuba=count, config={"comparisonDelta": None})),
            ("comparisonDelta absent", det(snuba=count, config={"comparisonDelta": DROP})),
            ("no resolve condition", det([c("gt", 9, 75)], snuba=count)),
            ("description string", det(snuba=count, description="why")),
            ("description absent", det(snuba=count, description=DROP)),
            ("name absent", det(snuba=count, name=DROP)),
            ("extra fields ignored", det(snuba=dict(count, extrapolationMode="unknown"), owner={"type": "team"})),
        ]
        for label, d in variants:
            with self.subTest(label):
                _, a = convert(d)
                self.assertIsNotNone(a.doc, notes(a))
                self.assertNotEqual(a.report["status"], "manual")

    def test_anomaly_settings_every_type(self):
        base = det([{"type": "anomaly_detection", "conditionResult": 75,
                     "comparison": {"sensitivity": "low", "thresholdType": 0, "seasonality": "auto"}}],
                   config={"detectionType": "dynamic"})
        anomaly = ("conditionGroup", "conditions", 0, "comparison")
        for path in (anomaly, anomaly + ("sensitivity",), anomaly + ("thresholdType",), anomaly + ("seasonality",)):
            for value in WRONG:
                d = copy.deepcopy(base)
                _set(d, path, value)
                try:
                    _, a = convert(d)
                except Exception as e:   # noqa: BLE001 - any exception is the failure being tested
                    self.fail(f"{path}={value!r}: {type(e).__name__}: {e}")
                self.assertEqual(a.report["status"], "manual")
                kinds = (dict,) if path == anomaly else (int,) if path[-1] == "thresholdType" else (str,)
                if not _accepted(value, kinds):
                    self.assertIn(f"`{_dotted(path)}`", notes(a), (path, value))


def _dotted(path):
    out = ""
    for k in path:
        out += f"[{k}]" if isinstance(k, int) else (f".{k}" if out else k)
    return out


class OtherTypesTest(unittest.TestCase):
    def test_other_types_reported(self):
        cron = {"id": "21", "name": "nightly", "type": "monitor_check_in_failure",
                "dataSources": [{"type": "cron_monitor", "queryObj": {
                    "config": {"schedule_type": "crontab", "schedule": "0 2 * * *"}}}]}
        kind, a = convert(cron)
        self.assertEqual((kind, a.report["type"], a.report["query"], a.report["status"]),
                         ("check_rules", "cron", "crontab 0 2 * * *", "manual"))
        self.assertIsNone(a.doc)
        for slug in ("error", "issue_stream"):
            kind, a = convert({"id": "22", "name": slug, "type": slug})
            self.assertEqual((kind, a.report["type"], a.report["status"]), ("check_rules", slug, "manual"))
            self.assertIn("issue semantics", notes(a))
        for t, shown in (("preprod_size_analysis", "preprod_size_analysis"), ("bogus", "bogus"), (DROP, "unknown")):
            d = _apply({"id": "24", "name": "x", "type": t}, {})
            kind, a = convert(d)
            self.assertEqual((kind, a.report["status"]), ("check_rules", "manual"))
            self.assertIn(f"`{shown}`", notes(a))
        up = {"id": "20", "name": "health", "type": "uptime_domain_failure",
              "dataSources": [{"type": "uptime_subscription", "queryObj": {"url": "https://api.example.com/h"}}]}
        kind, a = convert(up)
        self.assertEqual((kind, a.report["type"], a.report["status"], a.report["url"]),
                         ("synthetic_checks", "uptime", "manual", "https://api.example.com/h"))
        self.assertIsNone(a.doc)

    def test_missing_name_reported_with_id(self):
        _, a = convert(det(name=DROP))
        self.assertEqual(a.name, "Sentry detector 9")
        self.assertIn("name missing from export", notes(a))


@contextlib.contextmanager
def bundle_copy():
    with tempfile.TemporaryDirectory() as tmp:
        b = os.path.join(tmp, "bundle")
        shutil.copytree(FIXTURE, b)
        yield b


def edit_json(path, fn):
    with open(path) as f:
        doc = json.load(f)
    doc = fn(doc)
    with open(path, "w") as f:
        json.dump(doc, f)


def run(bundle, project_map=None):
    with contextlib.redirect_stdout(io.StringIO()):
        return SENTRY.convert(argparse.Namespace(project_map=project_map), bundle)


def ids(assets):
    return [a.report["id"] for a in assets]


def fixture(name):
    with open(os.path.join(FIXTURE, name)) as f:
        return json.load(f)


class ConvertBundleTest(unittest.TestCase):
    maxDiff = None

    def test_every_detector_and_issue_workflow_reported(self):
        """Every detector has an entry; of the workflows only the issue alert (40) has one. The routing
        workflows (5, 41, 42, 43) live on as their detectors' channels and notes (test_sentry_actions)."""
        with bundle_copy() as b:
            r = run(b)
        got = sorted(ids(r.check_rules) + ids(r.synthetic_checks))
        want = sorted([d["id"] for d in fixture("detectors.json")] + ["40"])
        self.assertEqual(got, want)
        self.assertEqual(ids(r.synthetic_checks), [d["id"] for d in fixture("detectors.json")
                                                   if d["type"] == "uptime_domain_failure"])
        wf = [a for a in r.check_rules if a.report["type"] == "workflow"]
        self.assertEqual(ids(wf), ["40"])
        self.assertEqual(wf[0].report["status"], "manual")
        self.assertIn("first_seen_event", notes(wf[0]))

    def test_numeric_id_order_and_shuffle_invariance(self):
        with bundle_copy() as b:
            first = run(b)
            edit_json(os.path.join(b, "detectors.json"), lambda d: random.Random(7).sample(d, len(d)))
            edit_json(os.path.join(b, "workflows.json"), lambda d: list(reversed(d)))
            second = run(b)
        self.assertEqual(ids(first.check_rules),
                         ["9", "10", "11", "12", "13", "14", "15", "16", "17", "21", "22", "23", "24", "100", "40"])
        for kind in ("check_rules", "synthetic_checks"):
            self.assertEqual([(a.doc, a.report) for a in getattr(first, kind)],
                             [(a.doc, a.report) for a in getattr(second, kind)])

    def test_never_skipped(self):
        with bundle_copy() as b:
            r = run(b)
        statuses = {a.report["status"] for a in r.check_rules + r.synthetic_checks}
        self.assertNotIn("skipped", statuses)
        self.assertEqual(statuses, {"translated", "approximated", "manual"} & statuses)

    def test_no_detectors_filter(self):
        with bundle_copy() as b:
            edit_json(os.path.join(b, "export.json"), lambda d: dict(d, filters={"no_detectors": True}))
            r = run(b)
        self.assertEqual((r.check_rules, r.synthetic_checks), ([], []))
        self.assertTrue(any("--no-detectors" in m for m in r.messages), r.messages)

    def test_dashboards_converted_and_project_filter_message(self):
        with bundle_copy() as b:
            for name in os.listdir(os.path.join(b, "dashboards")):
                os.remove(os.path.join(b, "dashboards", name))
            for i in ("12", "7"):
                with open(os.path.join(b, "dashboards", f"{i}.json"), "w") as f:
                    json.dump({"id": i, "title": f"dashboard {i}", "projects": [-1], "widgets": []}, f)
            edit_json(os.path.join(b, "export.json"),
                      lambda d: dict(d, filters={"project": {"slugs": ["backend", "web"], "ids": ["1", "2"]}}))
            r = run(b)
        self.assertEqual([a.source_id for a in r.dashboards], ["7", "12"])   # numeric order, not "12" < "7"
        self.assertFalse(any("not converted" in m for m in r.messages), r.messages)
        self.assertIn("backend, web", " ".join(r.messages))

    def test_dashboards_dir_missing_or_not_exported_is_said(self):
        with bundle_copy() as b:
            shutil.rmtree(os.path.join(b, "dashboards"))
            missing = run(b)
            edit_json(os.path.join(b, "export.json"), lambda d: dict(d, filters={"no_dashboards": True}))
            skipped = run(b)
        self.assertEqual((missing.dashboards, skipped.dashboards), ([], []))
        self.assertTrue(any("dashboards/ missing" in m for m in missing.messages), missing.messages)
        self.assertTrue(any("--no-dashboards" in m for m in skipped.messages), skipped.messages)

    def test_missing_export_json_refused(self):
        with bundle_copy() as b:
            os.remove(os.path.join(b, "export.json"))
            with self.assertRaisesRegex(SourceError, "export.json"):
                run(b)

    def test_missing_detectors_json_refused(self):
        with bundle_copy() as b:
            os.remove(os.path.join(b, "detectors.json"))
            with self.assertRaisesRegex(SourceError, "detectors.json"):
                run(b)

    def test_cli_refuses_bundle_without_marker_or_export_json(self):
        # cli.check_bundle lets a bundle with neither through (G6); Sentry convert must refuse it itself
        with bundle_copy() as b:
            os.remove(os.path.join(b, "export.json"))
            self.assertFalse(os.path.exists(os.path.join(b, sentry_pkg.MARKER)))
            out = os.path.join(os.path.dirname(b), "out")
            with mock.patch.object(cli, "load_env", lambda *a, **k: None), \
                    contextlib.redirect_stdout(io.StringIO()), \
                    self.assertRaisesRegex(SystemExit, "no export.json"):
                cli.main(["convert", "sentry", "--bundle", b, "--out", out])
            self.assertFalse(os.path.exists(out))

    def test_project_map_file_validation(self):
        with tempfile.TemporaryDirectory() as tmp, bundle_copy() as b:
            bad = {"list.yaml": "- a\n", "noprojects.yaml": "other: 1\n", "empty.yaml": "projects: {}\n",
                   "blank.yaml": "projects:\n  backend: ''\n", "number.yaml": "projects:\n  backend: 5\n",
                   "extra.yaml": "projects:\n  backend: checkout\nproject: {}\n"}
            for name, text in bad.items():
                with open(os.path.join(tmp, name), "w") as f:
                    f.write(text)
            for name in sorted(bad) + ["missing.yaml"]:
                with self.subTest(name), self.assertRaisesRegex(SourceError, name):
                    run(b, os.path.join(tmp, name))
            with self.assertRaisesRegex(SourceError, "backend"):
                run(b, os.path.join(tmp, "blank.yaml"))
            good = os.path.join(tmp, "good.yaml")
            with open(good, "w") as f:
                f.write("projects:\n  backend: checkout\n  nope: ghost\n")
            r = run(b, good)
        expr = rule(next(a for a in r.check_rules if a.report["id"] == "9"))["expr"]
        self.assertIn('service_name="checkout"', expr)
        self.assertTrue(any("`nope`" in m for m in r.messages), r.messages)

    def test_malformed_bundle_files_refused_naming_the_file(self):
        project = "`filters.project` must be an object with a list of project slugs"
        slug_id = "needs a string `slug` and a string or integer `id`"
        cases = [
            ("export.json", lambda d: dict(d, filters={"project": ["backend"]}), project),
            ("export.json", lambda d: dict(d, filters={"project": {"slugs": [1, ["x"]]}}), project),
            ("export.json", lambda d: dict(d, filters=[]), "`filters` is not an object"),
            ("export.json", lambda d: dict(d, source="datadog"), "does not describe a Sentry export"),
            ("projects.json", lambda d: [{"id": "1", "slug": ["backend"]}], slug_id),
            ("projects.json", lambda d: [{"id": "1", "slug": 7}], slug_id),
            ("projects.json", lambda d: [{"id": ["1"], "slug": "backend"}], slug_id),
            ("projects.json", lambda d: {"id": "1"}, "is not a list of objects"),
            ("detectors.json", lambda d: d + [5], "is not a list of objects"),
        ]
        for name, fn, reason in cases:
            with self.subTest(f"{name}: {reason}"), bundle_copy() as b:
                edit_json(os.path.join(b, name), fn)
                with self.assertRaises(SourceError) as cm:
                    run(b, None)
                self.assertIn(os.path.join(b, name), str(cm.exception))
                self.assertIn(reason, str(cm.exception))
        for name in ("projects.json", "detectors.json", "export.json"):
            with self.subTest(f"{name} is a directory"), bundle_copy() as b:
                os.remove(os.path.join(b, name))
                os.makedirs(os.path.join(b, name))
                with self.assertRaises(SourceError) as cm:
                    run(b)
                self.assertIn(f"{os.path.join(b, name)} cannot be read", str(cm.exception))

    def test_bundle_changed_while_reading_refused(self):
        real = sentry_pkg._load_json

        def publish_midway(path, *a, **kw):
            data = real(path, *a, **kw)
            if os.path.basename(path) == "detectors.json":   # another export publishes now
                exp = os.path.join(os.path.dirname(path), "export.json")
                with open(exp) as f:
                    text = f.read()
                with open(exp + ".new", "w") as f:
                    f.write(text)
                os.replace(exp + ".new", exp)
            return data

        with bundle_copy() as b, mock.patch.object(sentry_pkg, "_load_json", publish_midway):
            with self.assertRaisesRegex(SourceError, "bundle changed while converting; re-run"):
                run(b)


class CliTest(unittest.TestCase):
    def setUp(self):
        self.env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTRY_", "DASH0_", "DD_"))}

    def main(self, *argv):
        with mock.patch.dict(os.environ, self.env, clear=True), \
                mock.patch.object(cli, "load_env", lambda *a, **k: None), \
                contextlib.redirect_stdout(io.StringIO()):
            cli.main(list(argv))

    def test_export_without_token_clean_error(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = os.path.join(tmp, "out")
            with self.assertRaisesRegex(SystemExit, "SENTRY_AUTH_TOKEN"):
                self.main("export", "sentry", "--out", out)
            self.assertFalse(os.path.exists(out))

    def test_compare_sentry_clean_error(self):
        with tempfile.TemporaryDirectory() as tmp, bundle_copy() as b:
            out = os.path.join(tmp, "out")
            # the capability is checked first: no convert yet is not what the user needs to hear
            with self.assertRaisesRegex(SystemExit, "compare is not available for Sentry"):
                self.main("compare", "sentry", "--out", out)
            self.main("convert", "sentry", "--bundle", b, "--out", out, "--dataset", "t")
            with self.assertRaisesRegex(SystemExit, "compare is not available for Sentry"):
                self.main("compare", "sentry", "--out", out)


class FixtureUnchangedTest(unittest.TestCase):
    def test_convert_does_not_mutate_detectors(self):
        d = det()
        before = copy.deepcopy(d)
        convert(d)
        self.assertEqual(d, before)


if __name__ == "__main__":
    unittest.main()
