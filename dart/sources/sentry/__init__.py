"""Sentry source (sentry.io): dashboards, monitors (detectors) and alerts (workflows).

Credentials: SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL. Token scopes: org:read,
alerts:read, project:read; optional member:read and team:read (to resolve email recipients).

Bundle: dashboards/<id>.json, detectors.json, workflows.json, projects.json, members.json, teams.json,
export.json (the filters that limited the export). A file or directory that is absent was not exported
(flag or missing scope); `[]` means none exist. Volatile and personal fields (VOLATILE) are stripped.
"""
import json
import os
import re
import sys

from ...core.model import SourceInfo
from ..base import Source

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
# Run-time state and people, not configuration: stripped at any depth from dashboards, detectors, workflows.
VOLATILE = frozenset({
    "activeIncident", "createdBy", "dateAdded", "dateCreated", "dateUpdated", "isFavorited", "lastCheckIn",
    "lastSeen", "lastTriggered", "lastVisited", "latestGroup", "nextCheckIn", "nextCheckInLatest", "openIssues",
    "owner",
})


def _id_key(value):
    """Numeric ids in numeric order ("9" before "10"), then the rest alphabetically."""
    s = str(value)
    return (not s.isdigit(), int(s) if s.isdigit() else s)


def _sorted(items, key="id"):
    return sorted(items, key=lambda x: _id_key(x[key]))


def _strip(obj):
    """Drop VOLATILE keys at any depth: an unchanged config exports byte-identical and without user PII."""
    if isinstance(obj, dict):
        return {k: _strip(v) for k, v in obj.items() if k not in VOLATILE}
    if isinstance(obj, list):
        return [_strip(v) for v in obj]
    return obj


def _write_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


def _remove(path):
    if os.path.exists(path):
        os.remove(path)


def _reset_dir(path):
    os.makedirs(path, exist_ok=True)
    for f in os.listdir(path):
        os.remove(os.path.join(path, f))


def _member(m):
    """Only what email routing needs; pending invites (no user) cannot receive alerts."""
    teams = m.get("teams")
    return {"user_id": str(m["user"]["id"]), "email": m.get("email"),
            "teams": sorted(teams) if teams is not None else None}


def _dashboard_ids(args):
    return [i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()]


def _project_ids(slugs, projects):
    """--project slugs -> project ids (the API's `project` parameter takes ids); an unknown slug is an error."""
    if not slugs:
        return None
    by_slug = {p["slug"]: p["id"] for p in projects}
    unknown = sorted(set(slugs) - set(by_slug))
    if unknown:
        raise ValueError(f"--project: no Sentry project with slug {', '.join(unknown)}; nothing was written")
    return sorted({by_slug[s] for s in slugs}, key=_id_key)


def _filters(args):
    """What limited this export ({} = everything the token can read), so convert can tell partial from full."""
    f = {"dashboard_filter": sorted(args.dashboard_filter or []),
         "dashboard_id": sorted(set(_dashboard_ids(args)), key=_id_key),
         "project": sorted(set(args.project or [])),
         "no_dashboards": args.no_dashboards, "no_detectors": args.no_detectors}
    return {k: v for k, v in f.items() if v}


class SentrySource(Source):
    info = SourceInfo(key="sentry", display="Sentry")

    def add_export_args(self, sp):
        sp.add_argument("--dashboard-filter", action="append", metavar="TEXT",
                        help="only dashboards whose title contains TEXT (case-insensitive); repeat for several")
        sp.add_argument("--dashboard-id", action="append", metavar="ID",
                        help="only these dashboard ids; repeat or comma-separate. "
                             "Combined with --dashboard-filter, a dashboard matching either is exported")
        sp.add_argument("--project", action="append", metavar="SLUG",
                        help="only monitors and alerts of the project with this slug; repeat for several")
        sp.add_argument("--no-dashboards", action="store_true", help="skip dashboards")
        sp.add_argument("--no-detectors", action="store_true", help="skip monitors (detectors) and alerts (workflows)")

    # ------------------------------------------------------------------ export
    def export(self, args, out):
        """Fetch and check everything, then write: a failed export leaves the previous bundle as it was."""
        from . import client
        sentry = client.Sentry()
        projects = _sorted({"id": str(p["id"]), "slug": p["slug"]} for p in sentry.projects())
        project_ids = _project_ids(args.project, projects)
        dashboards = self._dashboards(sentry, args)
        flows = {} if args.no_detectors else {
            name: _sorted(_strip(getattr(sentry, name)(project_ids=project_ids)))
            for name in ("detectors", "workflows")}
        members, teams = sentry.members(), sentry.teams()
        denied = [s for s, v in (("member:read", members), ("team:read", teams)) if v is None]

        os.makedirs(out, exist_ok=True)
        ddir = os.path.join(out, "dashboards")
        if args.no_dashboards:
            if os.path.isdir(ddir):   # absent = not exported; an empty directory would read as "none exist"
                _reset_dir(ddir)
                os.rmdir(ddir)
        else:
            _reset_dir(ddir)
            for did, title, doc in dashboards:
                _write_json(os.path.join(ddir, f"{did}.json"), doc)
                print(f"  dashboard {did}  {title}")

        for name in ("detectors", "workflows"):
            path = os.path.join(out, f"{name}.json")
            if name not in flows:
                _remove(path)
                continue
            _write_json(path, flows[name])
            print(f"  {len(flows[name])} {name}")

        _write_json(os.path.join(out, "projects.json"), projects)
        print(f"  {len(projects)} projects")

        if denied:
            _remove(os.path.join(out, "members.json"))
            _remove(os.path.join(out, "teams.json"))
            print(f"  warning: the token lacks {' and '.join(denied)}; members.json and teams.json not written, "
                  "so email recipients will be unresolved", file=sys.stderr)
        else:
            members = _sorted((_member(m) for m in members if m.get("user")), "user_id")
            _write_json(os.path.join(out, "members.json"), members)
            _write_json(os.path.join(out, "teams.json"),
                        _sorted({"id": str(t["id"]), "slug": t["slug"], "name": t.get("name")} for t in teams))
            print(f"  {len(members)} members, {len(teams)} teams")
        _write_json(os.path.join(out, "export.json"), {"filters": _filters(args)})

    def _dashboards(self, sentry, args):
        """[(id, title, stripped dashboard)] for the selected dashboards; all ids are checked before any fetch."""
        if args.no_dashboards:
            return []
        summaries = sentry.dashboards()
        filters = [f.lower() for f in args.dashboard_filter or []]
        ids = _dashboard_ids(args)
        if filters or ids:
            # a dashboard is exported when it matches ANY title filter or ANY id
            summaries = [d for d in summaries
                         if str(d["id"]) in ids or any(f in (d.get("title") or "").lower() for f in filters)]
            for i in sorted(set(ids) - {str(d["id"]) for d in summaries}, key=_id_key):
                print(f"  warning: dashboard id {i} not found in Sentry", file=sys.stderr)
        bad = sorted(str(d["id"]) for d in summaries if not _SAFE_ID.match(str(d["id"])))
        if bad:
            raise ValueError(f"unexpected Sentry dashboard id(s) {bad}; nothing was written")
        return [(str(d["id"]), d.get("title"), _strip(sentry.dashboard(str(d["id"])))) for d in summaries]

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        raise NotImplementedError("Sentry convert lands in a later release")


SOURCE = SentrySource()
