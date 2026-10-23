"""Sentry source (sentry.io): dashboards, monitors (detectors) and alerts (workflows).

Credentials: SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL. Token scopes: org:read,
alerts:read, project:read; optional member:read and team:read (to resolve email recipients).

Bundle: dashboards/<id>.json, detectors.json, workflows.json, projects.json, members.json, teams.json,
export.json. A file or directory that is absent was not exported (flag or missing scope); `[]` means
none exist. export.json ({"version": 1, "filters": {...}}) records what limited the export; `{}` filters
means a full export. A bundle WITHOUT export.json is incomplete or of unknown origin, never "full".
Run-time state and personal data are stripped (see _strip), so an unchanged configuration exports
byte-identical. The bundle is written to a sibling temp directory and swapped in only when complete.
"""
import json
import os
import re
import shutil
import sys
import tempfile

from ...core.model import SourceInfo
from ..base import Source

EXPORT_VERSION = 1
BUNDLE_ENTRIES = frozenset({"dashboards", "detectors.json", "workflows.json", "projects.json", "members.json",
                            "teams.json", "export.json"})
_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")
# Run-time state and people, not configuration: stripped at any depth from dashboards, detectors, workflows.
VOLATILE = frozenset({
    "activeIncident", "createdBy", "dateAdded", "dateCreated", "dateUpdated", "isFavorited", "lastCheckIn",
    "lastSeen", "lastTriggered", "lastVisited", "latestGroup", "nextCheckIn", "nextCheckInLatest", "openIssues",
})
# Run-time state of each cron environment (ok / error / missed_checkin), only inside `environments[]`.
ENVIRONMENT_STATE = frozenset({"status"})
USER_OWNER_KEEP = ("type", "id")   # a user owner keeps who-it-is by id only; team owners are kept whole


def _id_key(value):
    """Numeric ids in numeric order ("9" before "10"), then the rest alphabetically."""
    s = str(value)
    return (not s.isdigit(), int(s) if s.isdigit() else s)


def _sorted(items, key="id"):
    return sorted(items, key=lambda x: _id_key(x[key]))


def _strip(obj, within=None):
    """Drop run-time state and personal data; `within` is the key holding obj (lists pass theirs on)."""
    if isinstance(obj, list):
        return [_strip(v, within) for v in obj]
    if not isinstance(obj, dict):
        return obj
    out = {}
    for k, v in obj.items():
        if k in VOLATILE or (within == "environments" and k in ENVIRONMENT_STATE):
            continue
        if k == "owner" and isinstance(v, dict) and v.get("type") == "user":
            v = {f: v[f] for f in USER_OWNER_KEEP if f in v}
        out[k] = _strip(v, k)
    return out


def _write_json(path, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")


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


def _filters(args, project_ids):
    """What limited this export ({} = everything the token can read), so convert can tell partial from full."""
    f = {"dashboard_filter": sorted(args.dashboard_filter or []),
         "dashboard_id": sorted(set(_dashboard_ids(args)), key=_id_key),
         "project": {"slugs": sorted(set(args.project)), "ids": project_ids} if args.project else None,
         "no_dashboards": args.no_dashboards, "no_detectors": args.no_detectors}
    return {k: v for k, v in f.items() if v}


def _check_replaceable(out):
    """The bundle directory is replaced whole, so refuse one holding anything a bundle does not."""
    if not os.path.exists(out):
        return
    foreign = sorted(set(os.listdir(out)) - BUNDLE_ENTRIES)
    ddir = os.path.join(out, "dashboards")
    if os.path.isdir(ddir):
        foreign += [f"dashboards/{f}" for f in sorted(os.listdir(ddir)) if not f.endswith(".json")]
    if foreign:
        raise ValueError(f"refusing to replace {out}: {', '.join(foreign)} is not part of a Sentry export bundle")


def _swap_in(stage, out):
    """Replace `out` with the finished `stage`; the old bundle is removed only after the new one is in place."""
    aside = None
    if os.path.exists(out):
        aside = tempfile.mkdtemp(prefix=f".{os.path.basename(out)}.old-", dir=os.path.dirname(out))
        os.replace(out, os.path.join(aside, "bundle"))
    try:
        os.replace(stage, out)
    except BaseException:
        if aside:
            os.replace(os.path.join(aside, "bundle"), out)
            os.rmdir(aside)
        raise
    if aside:
        shutil.rmtree(aside)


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
        """Write the bundle into a sibling temp directory and swap it in: a failed export changes nothing."""
        from . import client
        out = os.path.abspath(out)
        _check_replaceable(out)
        sentry = client.Sentry()
        os.makedirs(os.path.dirname(out), exist_ok=True)
        stage = tempfile.mkdtemp(prefix=f".{os.path.basename(out)}.tmp-", dir=os.path.dirname(out))
        try:
            self._write_bundle(sentry, args, stage)
            _swap_in(stage, out)
        except BaseException:
            shutil.rmtree(stage, ignore_errors=True)
            raise

    def _write_bundle(self, sentry, args, stage):
        projects = _sorted({"id": str(p["id"]), "slug": p["slug"]} for p in sentry.projects())
        project_ids = _project_ids(args.project, projects)
        _write_json(os.path.join(stage, "projects.json"), projects)
        print(f"  {len(projects)} projects")

        if not args.no_dashboards:   # absent = not exported; an empty directory means "none exist"
            self._write_dashboards(sentry, args, os.path.join(stage, "dashboards"))

        if not args.no_detectors:
            for name in ("detectors", "workflows"):
                items = _sorted(_strip(getattr(sentry, name)(project_ids=project_ids)))
                _write_json(os.path.join(stage, f"{name}.json"), items)
                print(f"  {len(items)} {name}")

        members, teams = sentry.members(), sentry.teams()
        denied = [s for s, v in (("member:read", members), ("team:read", teams)) if v is None]
        if denied:
            print(f"  warning: the token lacks {' and '.join(denied)}; members.json and teams.json not written, "
                  "so email recipients will be unresolved", file=sys.stderr)
        else:
            members = _sorted((_member(m) for m in members if m.get("user")), "user_id")
            _write_json(os.path.join(stage, "members.json"), members)
            _write_json(os.path.join(stage, "teams.json"),
                        _sorted({"id": str(t["id"]), "slug": t["slug"], "name": t.get("name")} for t in teams))
            print(f"  {len(members)} members, {len(teams)} teams")
        _write_json(os.path.join(stage, "export.json"),
                    {"version": EXPORT_VERSION, "filters": _filters(args, project_ids)})

    def _write_dashboards(self, sentry, args, ddir):
        os.makedirs(ddir)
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
        for d in summaries:
            did = str(d["id"])
            _write_json(os.path.join(ddir, f"{did}.json"), _strip(sentry.dashboard(did)))
            print(f"  dashboard {did}  {d.get('title')}")

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        raise NotImplementedError("Sentry convert lands in a later release")


SOURCE = SentrySource()
