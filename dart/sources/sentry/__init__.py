"""Sentry source (sentry.io): dashboards, monitors (detectors) and alerts (workflows).

Credentials: SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL. Token scopes: org:read,
alerts:read, project:read; optional member:read and team:read (to resolve email recipients).

Bundle: dashboards/<id>.json, detectors.json, workflows.json, projects.json, members.json, teams.json,
.dart-sentry-bundle (ownership marker) and export.json.

A bundle is complete ONLY when export.json exists: {"version": 1, "source": "sentry", "filters": {...}}.
`filters` records what limited the export ({} = everything the token can read). Readers must take
skipped kinds from `filters` (e.g. no_dashboards, no_detectors), never from whether a file or the
dashboards/ directory is present: a dashboards/ directory holding someone else's files survives
--no-dashboards. Inside a complete bundle, members.json / teams.json are absent when the token lacked
member:read / team:read, and `[]` means none exist.

Export takes a lock file in <out>, refuses an <out> holding another tool's bundle or symlinks at bundle
paths, fetches everything, writes the bundle into <out>/.dart-sentry-staging-*, then publishes: delete
export.json, move each file into place, remove bundle files this export no longer produces, fsync, and
write export.json last. An export that fails while publishing leaves no export.json, so the bundle reads
as incomplete. Files the bundle does not know (.DS_Store, notes) are never touched, and the --out
directory itself is never moved, replaced or chmod-ed.

Run-time state and personal data are stripped (see _strip), so an unchanged configuration exports
byte-identical.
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
SOURCE_KEY = "sentry"
EXPORT_FILE = "export.json"      # written last; its absence means "incomplete / unknown"
MARKER = ".dart-sentry-bundle"   # never removed: tells an interrupted Sentry bundle from someone else's files
LOCK_FILE = ".dart-sentry-export.lock"
DASHBOARDS = "dashboards"
LIST_FILES = ("detectors.json", "workflows.json", "projects.json", "members.json", "teams.json")
FOREIGN_ENTRIES = ("monitors.json", "metric-types.json", "synthetics")   # a Datadog bundle always has these
STAGING_PREFIX = ".dart-sentry-staging-"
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
        f.flush()
        os.fsync(f.fileno())


def _fsync_dir(path):
    """Best effort: make renames and deletions in `path` durable (POSIX only)."""
    if os.name != "posix":
        return
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    except OSError:
        pass
    finally:
        os.close(fd)


def _remove_file(path):
    """Remove a bundle file we own (a regular file; _check_out has refused symlinks at bundle paths)."""
    if os.path.isfile(path):
        os.remove(path)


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


def _read_source(path):
    try:
        with open(path) as f:
            doc = json.load(f)
    except ValueError:
        return None
    return doc.get("source") if isinstance(doc, dict) else None


def _check_out(out):
    """Refuse an `out` this export would damage: another tool's bundle, or symlinks at bundle paths."""
    foreign = [n for n in FOREIGN_ENTRIES if os.path.lexists(os.path.join(out, n))]
    if foreign:
        raise ValueError(f"{out} holds {', '.join(foreign)} from another tool's export; refusing to write a "
                         "Sentry bundle there (use another --out)")
    ddir = os.path.join(out, DASHBOARDS)
    links = [n for n in (*LIST_FILES, EXPORT_FILE, MARKER, DASHBOARDS) if os.path.islink(os.path.join(out, n))]
    if os.path.isdir(ddir) and DASHBOARDS not in links:
        links += [f"{DASHBOARDS}/{n}" for n in sorted(os.listdir(ddir))
                  if n.endswith(".json") and os.path.islink(os.path.join(ddir, n))]
    if links:
        raise ValueError(f"{out}: {', '.join(links)} is a symlink; an export only replaces files it wrote, "
                         "refusing")
    if os.path.lexists(os.path.join(out, EXPORT_FILE)):
        source = _read_source(os.path.join(out, EXPORT_FILE))
        if source != SOURCE_KEY:
            raise ValueError(f"{out}/{EXPORT_FILE} is from source {source!r}, not {SOURCE_KEY!r}; refusing to "
                             "overwrite another export (use another --out)")
    elif not os.path.exists(os.path.join(out, MARKER)) and os.path.isdir(ddir) \
            and any(n.endswith(".json") for n in os.listdir(ddir)):
        raise ValueError(f"{out}/{DASHBOARDS} holds *.json files of unknown origin (no {EXPORT_FILE}, no "
                         f"{MARKER}); refusing to delete them (use another --out)")


def _pid_alive(pid):
    if os.name != "posix":
        return True   # no safe probe: os.kill would terminate the process on Windows
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _acquire_lock(out):
    """One export per `out`: an O_EXCL lock file holding our PID; a dead holder's lock is removed."""
    path = os.path.join(out, LOCK_FILE)
    for _ in range(2):
        try:
            fd = os.open(path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
        except FileExistsError:
            try:
                with open(path) as f:
                    pid = int(f.read().strip())
            except (OSError, ValueError):
                pid = None
            if pid is None or _pid_alive(pid):
                raise RuntimeError(f"another export into {out} is running (lock {path}, pid {pid}); if none is, "
                                   f"delete {path}")
            print(f"  note: removing stale lock {path} of pid {pid}, which is gone", file=sys.stderr)
            os.remove(path)
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return path
    raise RuntimeError(f"could not take the export lock {path}; delete it if no export is running")


def _clean_stale_staging(out):
    for name in sorted(os.listdir(out)):
        if name.startswith(STAGING_PREFIX):
            path = os.path.join(out, name)
            print(f"  note: removing {path} left by an interrupted export", file=sys.stderr)
            shutil.rmtree(path)


def _publish(bundle, stage, out, with_dashboards):
    """Move the staged bundle into `out`: export.json goes first (deleted) and comes back last."""
    _remove_file(os.path.join(out, EXPORT_FILE))
    os.replace(os.path.join(stage, MARKER), os.path.join(out, MARKER))
    ddir = os.path.join(out, DASHBOARDS)
    if with_dashboards:
        os.makedirs(ddir, exist_ok=True)
    for rel in sorted(bundle):
        if rel == EXPORT_FILE:
            continue
        os.replace(os.path.join(stage, rel), os.path.join(out, rel))
    for name in LIST_FILES:   # known bundle files this export did not produce
        if name not in bundle:
            _remove_file(os.path.join(out, name))
    if os.path.isdir(ddir):
        for name in os.listdir(ddir):
            if name.endswith(".json") and f"{DASHBOARDS}/{name}" not in bundle:
                _remove_file(os.path.join(ddir, name))
        if not with_dashboards and not os.listdir(ddir):
            os.rmdir(ddir)   # kept when it still holds files that are not ours (.DS_Store, notes)
        else:
            _fsync_dir(ddir)
    _fsync_dir(out)
    os.replace(os.path.join(stage, EXPORT_FILE), os.path.join(out, EXPORT_FILE))
    _fsync_dir(out)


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
        """Fetch everything, stage it inside `out`, then publish; see the module docstring."""
        from . import client
        sentry = client.Sentry()
        created = not os.path.lexists(out)
        os.makedirs(out, exist_ok=True)
        lock = _acquire_lock(out)
        try:
            _check_out(out)
            bundle = self._fetch(sentry, args)   # {relative path: data}; nothing in `out` touched yet
            _clean_stale_staging(out)
            self._stage_and_publish(bundle, out, with_dashboards=not args.no_dashboards)
        finally:
            os.remove(lock)
            if created and not os.listdir(out):
                os.rmdir(out)   # a failed first export leaves nothing behind

    def _stage_and_publish(self, bundle, out, with_dashboards):
        stage = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=out)
        publishing = False
        try:
            os.mkdir(os.path.join(stage, DASHBOARDS))
            for rel, data in bundle.items():
                _write_json(os.path.join(stage, rel), data)
            with open(os.path.join(stage, MARKER), "w") as f:
                f.write(f"{SOURCE_KEY}\n")
                f.flush()
                os.fsync(f.fileno())
            publishing = True
            _publish(bundle, stage, out, with_dashboards)
        except BaseException:
            if publishing:
                print(f"  error: export interrupted while publishing; {out} is INCOMPLETE ({EXPORT_FILE} is "
                      "absent). Run export again.", file=sys.stderr)
            raise
        finally:
            shutil.rmtree(stage, ignore_errors=True)

    def _fetch(self, sentry, args):
        bundle = {}
        projects = _sorted({"id": str(p["id"]), "slug": p["slug"]} for p in sentry.projects())
        project_ids = _project_ids(args.project, projects)
        bundle["projects.json"] = projects
        print(f"  {len(projects)} projects")

        if not args.no_dashboards:   # absent = not exported; an empty directory means "none exist"
            for did, doc in self._dashboards(sentry, args):
                bundle[f"{DASHBOARDS}/{did}.json"] = doc

        if not args.no_detectors:
            for name in ("detectors", "workflows"):
                items = _sorted(_strip(getattr(sentry, name)(project_ids=project_ids)))
                bundle[f"{name}.json"] = items
                print(f"  {len(items)} {name}")

        members, teams = sentry.members(), sentry.teams()
        denied = [s for s, v in (("member:read", members), ("team:read", teams)) if v is None]
        if denied:
            print(f"  warning: the token lacks {' and '.join(denied)}; members.json and teams.json not written, "
                  "so email recipients will be unresolved", file=sys.stderr)
        else:
            bundle["members.json"] = _sorted((_member(m) for m in members if m.get("user")), "user_id")
            bundle["teams.json"] = _sorted({"id": str(t["id"]), "slug": t["slug"], "name": t.get("name")}
                                           for t in teams)
            print(f"  {len(bundle['members.json'])} members, {len(teams)} teams")
        bundle[EXPORT_FILE] = {"version": EXPORT_VERSION, "source": SOURCE_KEY,
                               "filters": _filters(args, project_ids)}
        return bundle

    def _dashboards(self, sentry, args):
        """[(id, stripped dashboard)] for the selected dashboards; all ids are checked before any fetch."""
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
        out = []
        for d in summaries:
            did = str(d["id"])
            out.append((did, _strip(sentry.dashboard(did))))
            print(f"  dashboard {did}  {d.get('title')}")
        return out

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        raise NotImplementedError("Sentry convert lands in a later release")


SOURCE = SentrySource()
