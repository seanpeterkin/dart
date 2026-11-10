"""Sentry workflow actions -> Dash0 notification channels, and how workflows link to detectors
(seanpeterkin/dart#14, phase C3). Fixtures keep the quantities that could diverge unequal: the user an
email targets is never the first member, the team's members are listed out of order."""
import json
import os
import unittest

from dart.core.model import Asset, SourceError, check_result
from dart.sources.sentry import actions, detectors
from dart.sources.sentry.actions import resolve_action
from test_sentry_detectors import CTX, bundle_copy, det, edit_json, run

MEMBERS = [{"user_id": "1", "email": "wrong@x", "teams": ["web"]},
           {"user_id": "232692", "email": "jane@x", "teams": ["backend"]},
           {"user_id": "7", "email": "zed@x", "teams": ["backend", "web"]},
           {"user_id": "8", "email": "amy@x", "teams": ["backend"]},
           {"user_id": "9", "email": None, "teams": ["backend"]}]
TEAMS = [{"id": "8", "slug": "web", "name": "Web"}, {"id": "40", "slug": "backend", "name": "Backend"}]


def act(type_="slack", display=None, ident=None, tt="specific", integration="1", data=None, status="active"):
    return {"id": "a1", "type": type_, "integrationId": integration, "data": data or {}, "status": status,
            "config": {"targetDisplay": display, "targetIdentifier": ident, "targetType": tt}}


def resolve(action, members=MEMBERS, teams=TEAMS):
    return resolve_action(action, members, teams)


def wf(wid="5", dets=("9",), acts=None, conditions=(), triggers=(), freq=10, enabled=True, env=None):
    return {"id": wid, "name": f"workflow {wid}", "enabled": enabled, "environment": env,
            "config": {} if freq is None else {"frequency": freq}, "detectorIds": list(dets),
            "triggers": {"logicType": "any-short", "conditions": list(triggers)},
            "actionFilters": [{"logicType": "all", "conditions": list(conditions),
                               "actions": list(acts if acts is not None else [act(display="#ops")])}]}


def linked(detector, workflows, members=MEMBERS, teams=TEAMS, bare=False):
    """The detector's asset after linking, with `detector` the only detector in the export. `bare`: an
    entry that starts translated with no notes (a converted metric rule is already approximated by the
    service.name assumption, which would hide what linking does to the status)."""
    al = detectors.alerts([detector], workflows, members, teams)
    if bare:
        asset = Asset(name="x", report={"status": "translated", "notes": []})
    else:
        _, asset = detectors.convert_detector(detector, CTX)
    detectors.link_alerts(asset, detector, al)
    return asset


def notes(asset):
    return asset.report["notes"]


def joined(asset):
    return " | ".join(notes(asset))


class ResolveActionTest(unittest.TestCase):
    def test_slack_channel_identity_includes_the_integration(self):
        o = resolve(act(display="#notify-errors", integration="1"))
        self.assertEqual((o.status, o.note), (actions.CHANNEL, None))
        self.assertEqual(o.channels, ({"id": "slack-1-notify-errors", "display": "Slack #notify-errors (integration 1)",
                                       "type": "slack", "target": "notify-errors"},))
        other = resolve(act(display="notify-errors", integration="2"))   # same name, another workspace
        self.assertEqual(other.channels[0]["target"], "notify-errors")
        self.assertNotEqual(other.channels[0]["id"], o.channels[0]["id"])

    def test_slack_without_a_name_never_uses_the_id(self):
        for display in ("", None, "#"):
            with self.subTest(display=display):
                o = resolve(act(display=display, ident="C123"))
                self.assertEqual((o.channels, o.status), ((), actions.UNRESOLVED))
                self.assertNotIn("C123", json.dumps(o.channels))
        self.assertIn("only id C123", resolve(act(display="", ident="C123")).note)
        dm = resolve(act(display="@jane", ident="U1"))
        self.assertEqual((dm.channels, dm.status), ((), actions.UNRESOLVED))
        self.assertIn("direct message", dm.note)
        no_integration = resolve(act(display="#ops", integration=None))
        self.assertEqual((no_integration.channels, no_integration.status), ((), actions.UNRESOLVED))

    def test_slack_message_extras_approximated(self):
        o = resolve(act(display="#ops", data={"tags": "env,release", "notes": ""}))
        self.assertEqual((o.status, len(o.channels)), (actions.APPROXIMATED, 1))
        self.assertIn("message tags not carried over", o.note)

    def test_oncall_and_teams(self):
        pd = resolve(act("pagerduty", "Backend on-call", "PSVC", integration="2", data={"priority": "default"}))
        self.assertEqual((pd.status, pd.channels[0]["type"], pd.channels[0]["target"], pd.channels[0]["id"]),
                         (actions.CHANNEL, "pagerduty", "Backend on-call", "pagerduty-2-Backend on-call"))
        crit = resolve(act("pagerduty", "Backend on-call", "PSVC", integration="2", data={"priority": "critical"}))
        self.assertEqual(crit.status, actions.APPROXIMATED)
        self.assertIn("severity `critical`", crit.note)
        og = resolve(act("opsgenie", "Platform", "OG", integration="4", data={"priority": "P1"}))
        self.assertEqual((og.status, og.channels[0]["type"]), (actions.APPROXIMATED, "opsgenie"))
        self.assertIn("priority `P1`", og.note)
        teams = resolve(act("msteams", "web-oncall", "19:x", integration="3"))
        self.assertEqual((teams.status, teams.channels[0]["type"], teams.channels[0]["target"]),
                         (actions.CHANNEL, "teams", "web-oncall"))
        for t in ("pagerduty", "opsgenie", "msteams"):
            with self.subTest(t):
                o = resolve(act(t, None, "PSVC"))
                self.assertEqual((o.channels, o.status), ((), actions.UNRESOLVED))
                self.assertIn("only id PSVC", o.note)

    def test_email_user_is_the_matching_member_not_the_first(self):
        o = resolve(act("email", None, "232692", tt="user", integration=None))
        self.assertEqual(o.status, actions.CHANNEL)
        self.assertEqual(o.channels, ({"id": "email-jane@x", "display": "jane@x", "type": "email_v2",
                                       "target": "jane@x"},))

    def test_email_user_members_not_exported_differs_from_user_not_found(self):
        missing = resolve(act("email", None, "232692", tt="user", integration=None), members=None)
        absent = resolve(act("email", None, "404", tt="user", integration=None))
        for o in (missing, absent):
            self.assertEqual((o.channels, o.status), ((), actions.UNRESOLVED))
        self.assertIn("member:read", missing.note)
        self.assertIn("not in members.json", absent.note)
        self.assertNotEqual(missing.note, absent.note)
        for tt in ("user", "team"):
            no_id = resolve(act("email", None, None, tt=tt, integration=None))
            self.assertEqual((no_id.channels, no_id.status), ((), actions.UNRESOLVED))
            self.assertIn(f"{tt} id missing from export", no_id.note)
        self.assertEqual(resolve(act("email", None, "232692", tt=True, integration=None)).status, actions.MANUAL)
        no_email = resolve(act("email", None, "9", tt="user", integration=None))
        self.assertEqual((no_email.channels, no_email.status), ((), actions.UNRESOLVED))
        twice = resolve(act("email", None, "1", tt="user", integration=None),
                        members=MEMBERS + [{"user_id": "1", "email": "other@x", "teams": []}])
        self.assertEqual((twice.channels, twice.status), ((), actions.UNRESOLVED))

    def test_integer_target_type_same_as_string(self):
        for as_int, as_str, ident in ((1, "user", "232692"), (2, "team", "40"), (4, "issue_owners", None)):
            with self.subTest(as_str):
                self.assertEqual(resolve(act("email", None, ident, tt=as_int, integration=None)),
                                 resolve(act("email", None, ident, tt=as_str, integration=None)))
        self.assertEqual(resolve(act("email", None, "232692", tt=1, integration=None)).channels[0]["target"], "jane@x")

    def test_email_team_expands_to_sorted_members(self):
        o = resolve(act("email", None, "40", tt="team", integration=None))
        self.assertEqual(o.status, actions.APPROXIMATED)
        self.assertEqual([c["target"] for c in o.channels], ["amy@x", "jane@x", "zed@x"])
        self.assertIn("expanded to its 3 current members", o.note)
        self.assertIn("1 without an email", o.note)
        self.assertEqual(o.target, "#backend")
        cases = [((MEMBERS, None), "team:read"), ((None, TEAMS), "member:read"), ((MEMBERS, TEAMS[:1]), "not in teams.json"),
                 (([dict(m, teams=None) for m in MEMBERS], TEAMS), "membership not exported"),
                 (([m for m in MEMBERS if m["user_id"] == "9"], TEAMS), "no member with an email")]
        for (members, teams), why in cases:
            with self.subTest(why):
                o = resolve(act("email", None, "40", tt="team", integration=None), members, teams)
                self.assertEqual((o.channels, o.status), ((), actions.UNRESOLVED))
                self.assertIn(why, o.note)

    def test_unroutable_actions_reported(self):
        cases = [(act("email", None, None, tt="issue_owners", integration=None), actions.MANUAL, "issue owners"),
                 (act("email", None, "x@y", tt="specific", integration=None), actions.MANUAL, "'specific'"),
                 (act("webhook", None, "webhooks", integration=None), actions.MANUAL, "webhook"),
                 (act("jira", "PROJ", "10"), actions.MANUAL, "`jira`"),
                 (act("discord", "#ops", "1"), actions.MANUAL, "`discord`"),
                 (act(display="#ops", status="disabled"), actions.INACTIVE, "disabled in Sentry"),
                 (dict(act(display="#ops"), status=None), actions.UNRESOLVED, "status missing"),
                 ("not an action", actions.MANUAL, "not an object")]
        for action, status, why in cases:
            with self.subTest(why):
                o = resolve(action)
                self.assertEqual((o.channels, o.status), ((), status))
                self.assertIn(why, o.note)


class LinkingTest(unittest.TestCase):
    def test_no_alert_differs_from_a_workflow_not_in_export(self):
        none = linked(det(workflowIds=[]), [], bare=True)
        dangling = linked(det(workflowIds=["404"]), [], bare=True)
        self.assertIn(detectors.NO_ALERT, notes(none))
        self.assertIn("workflow 404 not in export", notes(dangling))
        self.assertNotIn(detectors.NO_ALERT, notes(dangling))
        self.assertEqual((none.channels, dangling.channels), ([], []))
        self.assertEqual((none.report["status"], dangling.report["status"]), ("translated", "approximated"))

    def test_link_listed_only_on_the_workflow_is_found(self):
        a = linked(det(workflowIds=[]), [wf(dets=["9"])])
        self.assertEqual([c["id"] for c in a.channels], ["slack-1-ops"])
        b = linked(det(workflowIds=["5"]), [wf(dets=[])])   # and only on the detector
        self.assertEqual([c["id"] for c in b.channels], ["slack-1-ops"])

    def test_disabled_workflow_contributes_no_channels(self):
        a = linked(det(workflowIds=["5"]), [wf(enabled=False)], bare=True)
        self.assertEqual((a.channels, a.report["status"]), ([], "translated"))   # Sentry does not notify either
        self.assertIn("workflow 5 is disabled in Sentry; no channel from it", notes(a))
        unknown = linked(det(workflowIds=["5"]), [{k: v for k, v in wf().items() if k != "enabled"}], bare=True)
        self.assertEqual(unknown.channels, [])
        self.assertIn("enabled state missing from export", joined(unknown))
        self.assertEqual(unknown.report["status"], "approximated")

    def test_unroutable_action_keeps_the_rule_approximated_and_disabled(self):
        """The rule is still written; approximated rules are created disabled until someone checks them."""
        a = linked(det(environment=None, workflowIds=["5"]), [wf(acts=[act("webhook", None, "hooks", integration=None)])])
        self.assertIsNotNone(a.doc)
        rule = a.doc["spec"]["groups"][0]["rules"][0]
        self.assertEqual(rule["annotations"]["dash0-enabled"], "false")
        self.assertTrue(rule["annotations"]["description"].startswith("[MIGRATION: approximated, created disabled"))
        bare = linked(det(workflowIds=["5"]), [wf(acts=[act("webhook", None, "hooks", integration=None)])], bare=True)
        self.assertEqual(bare.report["status"], "approximated")
        self.assertEqual(a.report["actions"], [{"workflow": "5", "type": "webhook", "target": "hooks",
                                                "status": "manual", "note": actions._NO_EQUIVALENT["webhook"]}])
        self.assertEqual(a.channels, [])

    def test_faithful_routing_keeps_the_status(self):
        a = linked(det(workflowIds=["5"]), [wf(acts=[act(display="#ops"), act(display="#old", status="disabled")])],
                   bare=True)
        self.assertEqual(a.report["status"], "translated")
        self.assertEqual([x["status"] for x in a.report["actions"]], ["channel", "inactive"])
        unresolved = linked(det(workflowIds=["5"]), [wf(acts=[act(display="")])], bare=True)
        self.assertEqual(unresolved.report["status"], "approximated")

    def test_channels_deduplicated_and_sorted(self):
        flows = [wf("5", acts=[act(display="#zeta"), act(display="#alpha")]),
                 wf("6", acts=[act(display="#alpha"), act("email", None, "232692", tt="user", integration=None)])]
        a = linked(det(workflowIds=["5", "6"]), flows)
        self.assertEqual([c["id"] for c in a.channels], ["email-jane@x", "slack-1-alpha", "slack-1-zeta"])
        self.assertEqual(len(a.report["actions"]), 4)

    def test_frequency_filters_and_environment(self):
        cases = [(dict(freq=30), "every 30 minutes"), (dict(freq=None), "Sentry default 30 minutes"),
                 (dict(env="prod"), "environment `prod`"),
                 (dict(conditions=[{"type": "issue_priority_greater_or_equal", "comparison": 75}]),
                  "only at Sentry priority HIGH or higher"),
                 (dict(conditions=[{"type": "issue_priority_deescalating", "comparison": True}]),
                  "action filter `issue_priority_deescalating`")]
        for kw, why in cases:
            with self.subTest(why):
                a = linked(det(environment=None, workflowIds=["5"]), [wf(**kw)], bare=True)
                self.assertEqual(a.report["status"], "approximated")
                self.assertIn(why, joined(a))
                self.assertEqual(len(a.channels), 1)   # the channel is still created
        silent = linked(det(workflowIds=["5"]), [wf(acts=[])], bare=True)
        self.assertEqual((notes(silent), silent.channels, silent.report["status"]),
                         (["workflow 5: no actions"], [], "translated"))
        plain = linked(det(environment=None, workflowIds=["5"]), [wf()])
        self.assertEqual(notes(plain), ["assumed service.name = project slug `backend`",
                                        "threshold 1600 ms → 1.6 s", "threshold 250 ms → 0.25 s"])

    def test_unreadable_workflow_attaches_nothing(self):
        broken = dict(wf(), actionFilters={"actions": []})
        a = linked(det(workflowIds=["5"]), [broken], bare=True)
        self.assertEqual(a.channels, [])
        self.assertIn("workflow 5 cannot be read", joined(a))
        self.assertEqual(a.report["status"], "approximated")
        bad_ids = linked(det(workflowIds="5"), [wf()])   # still linked from the workflow side
        self.assertIn("`workflowIds` must list ids", joined(bad_ids))
        self.assertEqual(len(bad_ids.channels), 1)
        no_id = linked(det(id=None, workflowIds=["404"]), [], bare=True)
        self.assertEqual(notes(no_id), ["workflow 404 not in export"])
        missing = linked(det(), [wf()], bare=True)
        self.assertIn("workflowIds missing from export", joined(missing))
        self.assertEqual(missing.report["status"], "approximated")
        trigger = linked(det(workflowIds=["5"]), [wf(triggers=[{"type": "regression_event", "comparison": True}])],
                         bare=True)
        self.assertIn("workflow 5 also requires trigger regression_event", joined(trigger))
        self.assertEqual(trigger.report["status"], "approximated")


class WorkflowRoleTest(unittest.TestCase):
    def role(self, workflow, dets=None):
        dets = dets if dets is not None else [det(workflowIds=[])]
        return detectors.workflow_role(workflow, detectors.alerts(dets, [workflow], MEMBERS, TEAMS))

    def test_routing_only_for_monitors_without_triggers(self):
        self.assertEqual(self.role(wf()), detectors.ROUTING)
        self.assertEqual(self.role(dict(wf(), triggers=None)), detectors.ROUTING)   # no trigger group at all
        uptime = {"id": "9", "type": "uptime_domain_failure", "workflowIds": []}
        self.assertEqual(self.role(wf(), [uptime]), detectors.ROUTING)
        cases = [(wf(triggers=[{"type": "first_seen_event", "comparison": True}]), None),
                 (wf(), [{"id": "9", "type": "error", "workflowIds": []}]),
                 (wf(dets=["9", "77"]), None),   # 77 is not in the export
                 (wf(dets=[]), None),
                 ({k: v for k, v in wf().items() if k != "triggers"}, None),
                 (dict(wf(), detectorIds=None), None)]
        for workflow, dets in cases:
            with self.subTest(workflow=workflow, dets=dets):
                self.assertEqual(self.role(workflow, dets), detectors.ISSUE)

    def test_unreadable_workflow_is_an_issue_entry_saying_why(self):
        def filters(**kw):
            return [dict(wf()["actionFilters"][0], **kw)]
        cases = [({"id": None}, "id missing from export"),
                 ({"actionFilters": filters(actions="a1")}, "`actionFilters[0].actions` is str, expected a list"),
                 ({"actionFilters": filters(conditions=[{"type": 5}])}, "must list objects with a string `type`"),
                 ({"triggers": {"conditions": ["first_seen_event"]}}, "`triggers.conditions` must list objects"),
                 ({"config": {"frequency": "10"}}, "`config.frequency` is str, expected an integer")]
        for over, why in cases:
            with self.subTest(why):
                flow = dict(wf(), **over)
                self.assertEqual(self.role(flow), detectors.ISSUE)
                a = detectors.workflow_entry(flow, detectors.alerts([det(workflowIds=[])], [flow], MEMBERS, TEAMS))
                self.assertIn(f"{why}", joined(a))
                self.assertEqual((a.report["status"], a.channels, a.report["actions"]), ("manual", [], []))

    def test_issue_workflow_entry_keeps_its_channels(self):
        flow = wf("40", dets=["22", "77"], triggers=[{"type": "first_seen_event", "comparison": True}],
                  acts=[act("email", None, "232692", tt="user", integration=None)])
        error = {"id": "22", "type": "error", "workflowIds": ["40"]}
        al = detectors.alerts([error], [flow], MEMBERS, TEAMS)
        a = detectors.workflow_entry(flow, al)
        self.assertEqual((a.report["type"], a.report["status"], a.doc), ("workflow", "manual", None))
        self.assertEqual([c["target"] for c in a.channels], ["jane@x"])
        for needle in ("trigger first_seen_event", "detector 77 not in export", "detector 22 of type `error`"):
            self.assertIn(needle, joined(a))
        off = detectors.workflow_entry(dict(flow, enabled=False), al)
        self.assertEqual(off.channels, [])
        self.assertEqual(len(off.report["actions"]), 1)   # still listed for the human
        self.assertIn("alert is disabled in Sentry", joined(off))
        bad = detectors.workflow_entry(dict(flow, actionFilters=[7]), al)
        self.assertEqual((bad.channels, bad.report["actions"]), ([], []))
        self.assertIn("`actionFilters[0]` is int", joined(bad))
        lone = detectors.workflow_entry(wf("41", dets=[]), al)
        self.assertIn("no monitor (detector) connected", joined(lone))


class BundleTest(unittest.TestCase):
    def test_fixture_routes_every_channel_kind(self):
        with bundle_copy() as b:
            r = run(b)
        check_result(r)
        by_id = {a.report["id"]: a for a in r.check_rules + r.synthetic_checks}
        self.assertEqual([c["id"] for c in by_id["9"].channels], ["pagerduty-2-Backend on-call", "slack-1-backend-alerts"])
        self.assertEqual(by_id["11"].channels, by_id["9"].channels)   # linked from workflow 5's side only
        self.assertEqual({c["type"] for a in by_id.values() for c in a.channels},
                         {"slack", "pagerduty", "opsgenie", "teams", "email_v2"})
        self.assertEqual([c["target"] for c in by_id["10"].channels if c["type"] == "email_v2"],
                         ["jane@example.com", "omar@example.com"])
        self.assertEqual(by_id["12"].channels, [])
        self.assertIn("workflow 404 not in export", by_id["16"].report["notes"])
        self.assertIn(detectors.NO_ALERT, by_id["17"].report["notes"])
        self.assertEqual([c["target"] for c in by_id["40"].channels], ["jane@example.com"])
        self.assertFalse(any("members.json" in m for m in r.messages), r.messages)

    def test_uptime_check_carries_its_workflow_channels(self):
        """Admin API (26) is routed by workflow 5. Its credential headers keep it approximated and disabled
        until Terraform sets them; the channels attach regardless."""
        with bundle_copy() as b:
            r = run(b)
        check_result(r)
        check = next(a for a in r.synthetic_checks if a.report["id"] == "26")
        self.assertEqual([c["id"] for c in check.channels], ["pagerduty-2-Backend on-call", "slack-1-backend-alerts"])
        self.assertEqual(check.report["status"], "approximated")
        self.assertEqual(check.terraform["secret_headers"], ["Authorization", "X-Api-Key"])
        self.assertFalse(check.doc["spec"]["enabled"])
        self.assertNotIn(detectors.NO_ALERT, check.report["notes"])
        self.assertNotIn("5", [a.report["id"] for a in r.check_rules])   # still a routing workflow

    def test_members_and_teams_not_exported(self):
        with bundle_copy() as b:
            os.remove(os.path.join(b, "members.json"))
            os.remove(os.path.join(b, "teams.json"))
            r = run(b)
        self.assertTrue(any("members.json not in the bundle (the token lacked member:read)" in m for m in r.messages))
        self.assertTrue(any("teams.json not in the bundle (the token lacked team:read)" in m for m in r.messages))
        wf40 = next(a for a in r.check_rules if a.report["id"] == "40")
        self.assertEqual(wf40.channels, [])
        self.assertIn("member:read", " ".join(wf40.report["notes"]))

    def test_malformed_people_and_duplicate_workflows_refused(self):
        cases = [("members.json", lambda d: d + [{"user_id": 5, "email": "x@y", "teams": []}], "needs a string `user_id`"),
                 ("members.json", lambda d: [dict(d[0], teams="backend")], "a list or null `teams`"),
                 ("teams.json", lambda d: [{"id": "7"}], "team {'id': '7'} needs a string `slug`"),
                 ("workflows.json", lambda d: d + [dict(d[0])], "lists workflow 5 more than once")]
        for name, fn, reason in cases:
            with self.subTest(reason), bundle_copy() as b:
                edit_json(os.path.join(b, name), fn)
                with self.assertRaises(SourceError) as cm:
                    run(b)
                self.assertIn(reason, str(cm.exception))

    def test_duplicate_detector_ids_refused(self):
        """Links name detectors by id, so two with one id are ambiguous: refused like workflows.json."""
        cases = [("same id twice", lambda d: d + [dict(d[0])], "lists detector 9 more than once"),
                 ("integer and string spelling", lambda d: d + [dict(d[1], id=10)], "lists detector 10 more than once"),
                 ("several, in id order", lambda d: d + [dict(d[1]), dict(d[0])], "lists detector 9, 10 more than once")]
        for label, fn, reason in cases:
            with self.subTest(label), bundle_copy() as b:
                edit_json(os.path.join(b, "detectors.json"), fn)
                with self.assertRaises(SourceError) as cm:
                    run(b)
                self.assertIn("detectors.json " + reason, str(cm.exception))


if __name__ == "__main__":
    unittest.main()
