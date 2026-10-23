"""Sentry source (sentry.io): dashboards, monitors (detectors) and alerts (workflows).

Credentials: SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL. Token scopes: org:read,
alerts:read, project:read; optional member:read and team:read (to resolve email recipients).

Bundle: dashboards/<id>.json, detectors.json, workflows.json, projects.json, members.json, teams.json.
A file that is absent was not exported (flag or missing scope); `[]` means none exist.
"""
import json
import os
import re
import sys

from ...core.model import SourceInfo
from ..base import Source

_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _id_key(value):
    """Numeric ids in numeric order ("9" before "10"), then the rest alphabetically."""
    s = str(value)
    return (not s.isdigit(), int(s) if s.isdigit() else s)


def _sorted(items, key="id"):
    return sorted(items, key=lambda x: _id_key(x[key]))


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


class SentrySource(Source):
    info = SourceInfo(key="sentry", display="Sentry")

    def add_export_args(self, sp):
        sp.add_argument("--dashboard-filter", action="append", metavar="TEXT",
                        help="only dashboards whose title contains TEXT (case-insensitive); repeat for several")
        sp.add_argument("--dashboard-id", action="append", metavar="ID",
                        help="only these dashboard ids; repeat or comma-separate. "
                             "Combined with --dashboard-filter, a dashboard matching either is exported")
        sp.add_argument("--project", action="append", metavar="SLUG",
                        help="only monitors and alerts of this project; repeat for several")
        sp.add_argument("--no-dashboards", action="store_true", help="skip dashboards")
        sp.add_argument("--no-detectors", action="store_true", help="skip monitors (detectors) and alerts (workflows)")

    # ------------------------------------------------------------------ export
    def export(self, args, out):
        from . import client
        sentry = client.Sentry()
        self._export_dashboards(sentry, args, out)

        for name in ("detectors", "workflows"):
            path = os.path.join(out, f"{name}.json")
            if args.no_detectors:
                _remove(path)
                continue
            items = _sorted(getattr(sentry, name)(projects=args.project))
            _write_json(path, items)
            print(f"  {len(items)} {name}")

        projects = _sorted({"id": str(p["id"]), "slug": p["slug"]} for p in sentry.projects())
        _write_json(os.path.join(out, "projects.json"), projects)
        print(f"  {len(projects)} projects")

        members, teams = sentry.members(), sentry.teams()
        denied = [s for s, v in (("member:read", members), ("team:read", teams)) if v is None]
        if denied:
            _remove(os.path.join(out, "members.json"))
            _remove(os.path.join(out, "teams.json"))
            print(f"  warning: the token lacks {' and '.join(denied)}; members.json and teams.json not written, "
                  "so email recipients will be unresolved", file=sys.stderr)
            return
        members = _sorted((_member(m) for m in members if m.get("user")), "user_id")
        _write_json(os.path.join(out, "members.json"), members)
        _write_json(os.path.join(out, "teams.json"),
                    _sorted({"id": str(t["id"]), "slug": t["slug"], "name": t.get("name")} for t in teams))
        print(f"  {len(members)} members, {len(teams)} teams")

    def _export_dashboards(self, sentry, args, out):
        ddir = os.path.join(out, "dashboards")
        _reset_dir(ddir)
        summaries = [] if args.no_dashboards else sentry.dashboards()
        filters = [f.lower() for f in args.dashboard_filter or []]
        ids = [i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()]
        if filters or ids:
            # a dashboard is exported when it matches ANY title filter or ANY id
            summaries = [d for d in summaries
                         if str(d["id"]) in ids or any(f in (d.get("title") or "").lower() for f in filters)]
            for i in sorted(set(ids) - {str(d["id"]) for d in summaries}, key=_id_key):
                print(f"  warning: dashboard id {i} not found in Sentry", file=sys.stderr)
        for s in summaries:
            did = str(s["id"])
            if not _SAFE_ID.match(did):
                raise ValueError(f"unexpected Sentry dashboard id {did!r}")
            _write_json(os.path.join(ddir, f"{did}.json"), sentry.dashboard(did))
            print(f"  dashboard {did}  {s.get('title')}")

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        raise NotImplementedError("Sentry convert lands in a later release")


SOURCE = SentrySource()
