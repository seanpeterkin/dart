"""Sentry dashboards -> Dash0 (Perses) dashboards (dart.sources.sentry.dashboards).

seanpeterkin/dart#14, phase D. Unit tests drive dashboards.convert_dashboard with small in-test dicts
shaped like Sentry's DashboardDetailsModelSerializer output; the convert-level test runs the source over
tests/fixtures/sentry.
"""
import argparse
import json
import os
import unittest

from dart.core.model import STATUSES, check_result
from dart.sources.sentry import SOURCE as SENTRY
from dart.sources.sentry import dashboards
from dart.sources.sentry.detectors import Ctx
from dart.sources.sentry.options import SentryOptions, project_filter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
FIXTURE = os.path.join(ROOT, "tests", "fixtures", "sentry")
PROJECTS = [{"id": "1", "slug": "backend"}, {"id": "2", "slug": "web"}]
CTX = Ctx(SENTRY.info, SentryOptions(), PROJECTS)


def wid(display="line", aggregates=("count()",), conditions="", columns=(), name="", widget_type="spans",
        layout=None, **top):
    w = {"id": "1", "title": f"{display} widget", "displayType": display, "widgetType": widget_type,
         "interval": "5m", "limit": None, "layout": layout,
         "queries": [{"name": name, "aggregates": list(aggregates), "columns": list(columns), "fields": [],
                      "conditions": conditions, "orderby": "", "isHidden": False}]}
    w.update(top)
    return w


def dash(*widgets, **top):
    d = {"id": "7", "title": "Backend", "projects": [-1], "environment": [], "filters": {}, "widgets": list(widgets)}
    d.update(top)
    return d


def convert(d, ctx=CTX):
    asset = dashboards.convert_dashboard(d, ctx)
    return asset, asset.report["widgets"]


def panels(asset):
    """Panels in widget order (the report rows name them)."""
    return [asset.doc["spec"]["panels"][w["panel_id"]] for w in asset.report["widgets"]]


def exprs(panel):
    return [q["spec"]["plugin"]["spec"]["query"] for q in panel["spec"].get("queries", [])]


def items(asset):
    return [g for lay in asset.doc["spec"]["layouts"] for g in lay["spec"]["items"]]


class LayoutTest(unittest.TestCase):
    def test_layout_scaled_from_sentry_grid(self):
        a, _ = convert(dash(wid(layout={"x": 1, "y": 2, "w": 3, "h": 5, "minH": 2})))
        it = items(a)[0]
        self.assertEqual((it["x"], it["y"], it["width"], it["height"]), (4, 6, 12, 15))

    def test_missing_layout_uses_sentry_default_size_below_placed_widgets(self):
        a, rows = convert(dash(wid(layout={"x": 0, "y": 0, "w": 6, "h": 2, "minH": 2}), wid(), wid("big_number")))
        got = [(i["x"], i["y"], i["width"], i["height"]) for i in items(a)]
        # Sentry defaults: width 2 columns, height 2 rows (1 for big numbers), placed after laid-out widgets
        self.assertEqual(got, [(0, 0, 24, 6), (0, 6, 8, 6), (8, 6, 8, 3)])
        a, _ = convert(dash(wid()))
        self.assertEqual([(i["x"], i["y"], i["width"], i["height"]) for i in items(a)], [(0, 0, 8, 6)])

    def test_invalid_layout_placed_automatically_with_note(self):
        a, rows = convert(dash(wid(layout={"x": 5, "y": 0, "w": 3, "h": 2})))
        self.assertEqual((items(a)[0]["x"], items(a)[0]["width"]), (0, 8))
        self.assertTrue(any("layout" in n for n in rows[0]["notes"]), rows[0]["notes"])


class DisplayTypeTest(unittest.TestCase):
    def test_line_is_time_series_over_interval(self):
        a, rows = convert(dash(wid("line")))
        p = panels(a)[0]["spec"]
        self.assertEqual(p["plugin"]["kind"], "TimeSeriesChart")
        self.assertNotIn("visual", p["plugin"]["spec"])
        self.assertNotIn("yAxis", p["plugin"]["spec"])   # a count has no time unit
        self.assertEqual(exprs(panels(a)[0]), ['sum (increase({otel_metric_name="dash0.spans"}[$__interval]))'])
        self.assertEqual((rows[0]["status"], rows[0]["type"]), ("translated", "spans/line"))
        self.assertEqual(rows[0]["queries"][0]["promql"], exprs(panels(a)[0])[0])

    def test_bar_displays_bars(self):
        a, rows = convert(dash(wid("bar")))
        self.assertEqual(panels(a)[0]["spec"]["plugin"]["spec"]["visual"], {"display": "bar"})
        self.assertEqual(rows[0]["status"], "translated")

    def test_big_number_duration_is_stat_over_range_in_seconds(self):
        a, rows = convert(dash(wid("big_number", ["p95(span.duration)"])))
        plugin = panels(a)[0]["spec"]["plugin"]
        self.assertEqual(plugin["kind"], "StatChart")
        self.assertEqual(plugin["spec"]["calculation"], "last-number")
        self.assertEqual(plugin["spec"]["format"], {"unit": "seconds"})
        self.assertEqual(exprs(panels(a)[0]), [
            'histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red"}[$__range])))'])
        self.assertEqual(rows[0]["status"], "translated")

    def test_unit_comes_from_the_built_query_not_the_aggregate_text(self):
        """F2: a ratio is never seconds, a duration line chart is."""
        a, _ = convert(dash(wid("big_number", ["failure_rate()"]), wid("line", ["avg(span.duration)"])))
        stat, line = panels(a)
        self.assertNotEqual(stat["spec"]["plugin"]["spec"]["format"].get("unit"), "seconds")
        self.assertEqual(line["spec"]["plugin"]["spec"].get("yAxis"), {"format": {"unit": "seconds"}})

    def test_area_table_top_n_are_approximated(self):
        a, rows = convert(dash(wid("area"), wid("table", columns=["http.route"]), wid("top_n", columns=["http.route"]),
                               wid("top_n", columns=["http.route"], limit=3)))
        self.assertEqual([r["status"] for r in rows], ["approximated"] * 4)
        area, table, top5, top3 = panels(a)
        self.assertEqual(area["spec"]["plugin"]["kind"], "TimeSeriesChart")
        self.assertEqual(table["spec"]["plugin"]["kind"], "TimeSeriesTable")
        # perses/plugins time-series-table.cue: spec is closed (selection, actions)
        self.assertLessEqual(set(table["spec"]["plugin"]["spec"]), {"selection", "actions"})
        self.assertIn("[$__range]", exprs(table)[0])
        self.assertTrue(exprs(top5)[0].startswith("topk(5, "), exprs(top5))
        self.assertTrue(exprs(top3)[0].startswith("topk(3, "), exprs(top3))

    def test_grouped_chart_notes_sentry_top_groups(self):
        _, rows = convert(dash(wid("line", columns=["http.route"], limit=3)))
        self.assertEqual(rows[0]["status"], "approximated")
        self.assertTrue(any("top 3 groups" in n for n in rows[0]["notes"]), rows[0]["notes"])

    def test_one_query_per_aggregate_named_by_alias(self):
        a, rows = convert(dash(wid("line", ["count()", "p95(span.duration)"], name="api")))
        qs = panels(a)[0]["spec"]["queries"]
        self.assertEqual([q["spec"]["plugin"]["spec"]["seriesNameFormat"] for q in qs], ["api", "api"])
        self.assertEqual(len(rows[0]["queries"]), 2)
        # a count and a duration on one axis: no unit fits both, so none is set and the row says so
        self.assertNotIn("yAxis", panels(a)[0]["spec"]["plugin"]["spec"])
        self.assertEqual(rows[0]["status"], "approximated")

    def test_grouped_series_named_by_group_labels(self):
        a, _ = convert(dash(wid("line", columns=["http.route"])))
        q = panels(a)[0]["spec"]["queries"][0]["spec"]["plugin"]["spec"]
        self.assertEqual(q["seriesNameFormat"], "{{http_route}}")

    def test_big_number_shows_the_selected_aggregate(self):
        w = wid("big_number", ["count()", "p95(span.duration)"])
        w["queries"][0]["selectedAggregate"] = 1
        a, _ = convert(dash(w))
        self.assertEqual(len(exprs(panels(a)[0])), 1)
        self.assertIn("histogram_quantile(0.95", exprs(panels(a)[0])[0])

    def test_logs_list_is_a_log_table(self):
        w = wid("table", [], "severity:error timeout", widget_type="logs")
        w["queries"][0]["fields"] = ["timestamp", "message", "severity"]
        a, rows = convert(dash(w))
        plugin = panels(a)[0]["spec"]["plugin"]
        self.assertEqual(plugin["kind"], "LogTable")
        self.assertIn({"key": "otel.log.severity.range", "operator": "is", "value": "ERROR"}, plugin["spec"]["filters"])
        self.assertIn({"key": "otel.log.body", "operator": "contains", "value": "timeout"}, plugin["spec"]["filters"])
        self.assertTrue(rows[0]["queries"][0]["promql"].startswith("LogTable filters:"))
        self.assertEqual(rows[0]["status"], "approximated")

    def test_spans_list_without_aggregates_is_manual(self):
        a, rows = convert(dash(wid("table", [])))
        self.assertEqual(rows[0]["status"], "manual")
        self.assertEqual(panels(a)[0]["spec"]["plugin"]["kind"], "Markdown")

    def test_text_widget_is_markdown_from_description(self):
        w = wid("text", [], widget_type=None, description="## Runbook\nsee *wiki*", queries=[])
        a, rows = convert(dash(w))
        self.assertEqual(panels(a)[0]["spec"]["plugin"], {"kind": "Markdown", "spec": {"text": "## Runbook\nsee *wiki*"}})
        self.assertEqual((rows[0]["status"], rows[0]["type"]), ("translated", "text"))

    def test_unsupported_widgets_become_manual_markdown(self):
        w_missing = wid("line")
        del w_missing["displayType"]
        cases = [wid("table", [], widget_type="issue"), wid("wheel"), w_missing, wid("line", widget_type="metrics"),
                 wid("line", ["count_unique(user)"])]
        a, rows = convert(dash(*cases))
        self.assertEqual(len(rows), len(cases))   # no widget is dropped
        for p, r in zip(panels(a), rows, strict=True):
            self.assertEqual(p["spec"]["plugin"]["kind"], "Markdown", r)
            self.assertEqual(r["status"], "manual", r)
            self.assertTrue(r["notes"], r)
            self.assertEqual(r["queries"], [])
        # each says why in its own terms; an issue list is not "a list of events"
        self.assertEqual(rows[0]["notes"], ["Sentry widget type `issue` has no Dash0 equivalent"])
        self.assertEqual(rows[3]["notes"], ["Sentry widget type `metrics` has no Dash0 equivalent"])


class FilterTest(unittest.TestCase):
    def test_project_ids_filter_every_query_noted_once(self):
        a, rows = convert(dash(wid("line", ["count()", "epm()"]), wid("big_number"), projects=[1, 2]))
        f, note = project_filter(["backend", "web"], CTX.opts)
        self.assertEqual(f.values, ("backend", "web"))
        all_exprs = [e for p in panels(a) for e in exprs(p)]
        self.assertEqual(len(all_exprs), 3)
        for e in all_exprs:
            self.assertIn('service_name=~"^(?:backend|web)$"', e)
        for r in rows:
            self.assertEqual(r["notes"].count(note), 1, r["notes"])
            self.assertEqual(r["status"], "approximated")

    def test_all_projects_is_no_filter_and_translated(self):
        a, rows = convert(dash(wid(), projects=[-1]))
        self.assertEqual(rows[0]["status"], "translated")
        self.assertEqual(exprs(panels(a)[0]), ['sum (increase({otel_metric_name="dash0.spans"}[$__interval]))'])

    def test_my_projects_is_no_filter_and_approximated(self):
        a, rows = convert(dash(wid(), projects=[]))
        self.assertNotIn("service_name", exprs(panels(a)[0])[0])
        self.assertEqual(rows[0]["status"], "approximated")
        self.assertTrue(any("My Projects" in n for n in rows[0]["notes"]), rows[0]["notes"])

    def test_unresolved_project_is_manual_and_says_why(self):
        _, unknown = convert(dash(wid(), projects=[99]))
        _, unexported = convert(dash(wid(), projects=[1]), Ctx(SENTRY.info, SentryOptions(), None))
        _, missing = convert(dash(wid(), projects=None))
        notes = []
        for rows in (unknown, unexported, missing):
            self.assertEqual(rows[0]["status"], "manual")
            notes.append(rows[0]["notes"][-1])
        self.assertEqual(len(set(notes)), 3, notes)

    def test_environment_filters_every_query(self):
        a, rows = convert(dash(wid(), wid("big_number"), environment=["prod"]))
        for p in panels(a):
            self.assertIn('deployment_environment_name="prod"', exprs(p)[0])
        self.assertEqual([r["status"] for r in rows], ["translated", "translated"])
        a, _ = convert(dash(wid(), environment=["prod", "staging"]))
        self.assertIn('deployment_environment_name=~"^(?:prod|staging)$"', exprs(panels(a)[0])[0])

    def test_errors_widget_counts_exception_span_events(self):
        a, rows = convert(dash(wid(widget_type="error-events")))
        e = exprs(panels(a)[0])[0]
        self.assertIn('otel_metric_name="dash0.span.events"', e)
        self.assertIn('otel_span_event_name="exception"', e)
        self.assertEqual(rows[0]["status"], "approximated")

    def test_release_filter_reaches_every_query(self):
        a, rows = convert(dash(wid(), wid(widget_type="logs"), filters={"release": ["backend@1.4.0"]}))
        for p in panels(a):
            self.assertIn('service_version="backend@1.4.0"', exprs(p)[0])
        self.assertEqual([r["status"] for r in rows], ["approximated", "approximated"])

    def test_global_filter_applies_to_its_dataset_only(self):
        gf = [{"dataset": "logs", "tag": {"key": "severity"}, "value": "severity:[error]"}]
        a, _ = convert(dash(wid(widget_type="logs"), wid(widget_type="spans"), filters={"globalFilter": gf}))
        logs, spans = (exprs(p)[0] for p in panels(a))
        self.assertIn('otel_log_severity_range="ERROR"', logs)
        self.assertNotIn("severity", spans)

    def test_unknown_dashboard_filter_is_manual(self):
        _, rows = convert(dash(wid(), filters={"releaseId": ["42"]}))
        self.assertEqual(rows[0]["status"], "manual")
        self.assertIn("releaseId", " ".join(rows[0]["notes"]))


class LogTableFilterTest(unittest.TestCase):
    """Sentry log-list filters reach the LogTable with Sentry's meaning, or the widget is manual."""

    def log_table(self, conditions):
        a, rows = convert(dash(wid("table", [], conditions, widget_type="logs")))
        return panels(a)[0]["spec"]["plugin"], rows[0]

    def test_has_is_set_and_not_has_is_not_set(self):
        for cond, op in (("has:environment", "is_set"), ("!has:environment", "is_not_set")):
            plugin, row = self.log_table(cond)
            self.assertEqual(plugin["spec"]["filters"], [{"key": "deployment.environment.name", "operator": op}], cond)
            self.assertEqual(row["status"], "translated", cond)

    def test_question_mark_is_a_literal_character(self):
        cases = (("environment:a?b", {"key": "deployment.environment.name", "operator": "is", "value": "a?b"}),
                 ("environment:prod*", {"key": "deployment.environment.name", "operator": "starts_with",
                                        "value": "prod"}),
                 ("environment:p*?x", {"key": "deployment.environment.name", "operator": "matches",
                                       "value": "^(?:p.*\\?x)$"}),
                 ('message:"a?b"', {"key": "otel.log.body", "operator": "contains", "value": "a?b"}))
        for cond, flt in cases:
            plugin, _ = self.log_table(cond)
            self.assertEqual(plugin["spec"]["filters"], [flt], cond)

    def test_wildcard_in_full_text_is_manual_with_a_note(self):
        plugin, row = self.log_table("err*")
        self.assertEqual(plugin["kind"], "Markdown")
        self.assertEqual(row["status"], "manual")
        self.assertTrue(any("err*" in n and "log table" in n for n in row["notes"]), row["notes"])

    def test_plain_filter_still_translates(self):
        plugin, _ = self.log_table("environment:prod")
        self.assertEqual(plugin["spec"]["filters"],
                         [{"key": "deployment.environment.name", "operator": "is", "value": "prod"}])


class DashboardTest(unittest.TestCase):
    def test_dashboard_document(self):
        a, _ = convert(dash(wid(), period="7d"))
        self.assertEqual((a.name, a.source_id), ("Backend", "7"))
        self.assertEqual(a.doc["metadata"]["labels"], {"migrated-from": "sentry", "source-id": "7"})
        self.assertEqual(a.doc["spec"]["duration"], "7d")
        self.assertEqual(a.report["id"], "7")

    def test_prebuilt_dashboard_is_reported_manual(self):
        a, rows = convert(dash(prebuiltId=1))
        self.assertEqual([r["status"] for r in rows], ["manual"])
        self.assertEqual(panels(a)[0]["spec"]["plugin"]["kind"], "Markdown")

    def test_widgets_missing_is_reported_not_empty(self):
        d = dash()
        del d["widgets"]
        _, rows = convert(d)
        self.assertEqual([r["status"] for r in rows], ["manual"])


class ConvertFixtureTest(unittest.TestCase):
    def test_every_fixture_widget_is_reported_and_none_skipped(self):
        args = argparse.Namespace(project_map=None)
        result = SENTRY.convert(args, FIXTURE)
        check_result(result)
        ddir = os.path.join(FIXTURE, "dashboards")
        fixtures = {}
        for name in os.listdir(ddir):
            if name.endswith(".json"):
                with open(os.path.join(ddir, name)) as f:
                    d = json.load(f)
                fixtures[str(d["id"])] = len(d["widgets"])
        self.assertEqual({a.source_id: len(a.report["widgets"]) for a in result.dashboards}, fixtures)
        statuses = {w["status"] for a in result.dashboards for w in a.report["widgets"]}
        self.assertEqual(statuses, {"translated", "approximated", "manual"})
        self.assertTrue(statuses <= set(STATUSES) - {"skipped"})
        self.assertFalse(any("not converted yet" in m for m in result.messages), result.messages)
        # the fixtures keep driving every displayType row of the design (seanpeterkin/dart#14 section 5.3)
        types = {w["type"] for a in result.dashboards for w in a.report["widgets"]}
        for t in ("spans/line", "spans/area", "error-events/bar", "spans/big_number", "spans/table", "spans/top_n",
                  "logs/table", "text", "issue/table", "spans/wheel", "metrics/line", "spans/None"):
            self.assertIn(t, types)
        kinds = {p["spec"]["plugin"]["kind"] for a in result.dashboards for p in a.doc["spec"]["panels"].values()}
        self.assertEqual(kinds, {"TimeSeriesChart", "StatChart", "TimeSeriesTable", "LogTable", "Markdown"})


if __name__ == "__main__":
    unittest.main()
