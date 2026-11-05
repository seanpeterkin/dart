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
from collections import Counter

from ...core import bundle as core_bundle
from ...core.bundle import EXPORT_FILE, EXPORT_VERSION   # noqa: F401  (EXPORT_FILE is re-exported)
from ...core.model import ConvertResult, SourceError, SourceInfo
from ..base import Source
from .errors import SentryError
from .options import SentryOptions

SOURCE_KEY = "sentry"
MARKER = core_bundle.marker(SOURCE_KEY)   # never removed: tells an interrupted Sentry bundle from someone else's files
LOCK_FILE = core_bundle.lock_file(SOURCE_KEY)
DASHBOARDS = "dashboards"
LIST_FILES = ("detectors.json", "workflows.json", "projects.json", "members.json", "teams.json")
STAGING_PREFIX = core_bundle.staging_prefix(SOURCE_KEY)
_write_json = core_bundle.write_json   # module-level, so tests can make one write fail
_fsync_dir = core_bundle.fsync_dir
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
    return (not s.isdecimal(), int(s) if s.isdecimal() else s)   # isdigit() accepts "²", which int() refuses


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


def _remove_file(path):
    """Remove a bundle file we own (a regular file; _check_out has refused symlinks at bundle paths)."""
    if os.path.isfile(path):
        os.remove(path)


def _load_json(path):
    """A bundle file's JSON; a broken one is the user's to fix (re-export), not a traceback."""
    try:
        with open(path) as f:
            return json.load(f)
    except OSError as e:   # a directory, unreadable, a dangling symlink
        raise SourceError(f"{path} cannot be read ({e.strerror or e}); run export again") from None
    except ValueError as e:
        raise SourceError(f"{path} is not valid JSON ({e}); run export again") from None


def _strings(v):
    return isinstance(v, list) and all(isinstance(x, str) for x in v)


def _shape_problem(name, doc):
    """What makes bundle file `name` unusable for convert, or None. Detector and workflow content is
    checked per item by the converters (a bad item is reported, not fatal); everything else is here."""
    if name == EXPORT_FILE:
        if not isinstance(doc, dict) or doc.get("source") != SOURCE_KEY:
            return "does not describe a Sentry export"
        filters = doc.get("filters")
        if not isinstance(filters, dict):
            return "`filters` is not an object"
        project = filters.get("project")
        if project is not None and not (isinstance(project, dict) and _strings(project.get("slugs"))):
            return "`filters.project` must be an object with a list of project slugs"
        return None
    if not isinstance(doc, list) or not all(isinstance(i, dict) for i in doc):
        return "is not a list of objects"
    if name in ("projects.json", "teams.json"):
        for p in doc:
            pid, slug = p.get("id"), p.get("slug")
            if not (isinstance(slug, str) and slug) or not isinstance(pid, (str, int)) or isinstance(pid, bool):
                return f"{name[:-6]} {p!r} needs a string `slug` and a string or integer `id`"
    if name == "members.json":
        for m in doc:
            if not isinstance(m.get("user_id"), str) or not isinstance(m.get("email"), (str, type(None))) \
                    or not (m.get("teams") is None or _strings(m.get("teams"))):
                return f"member {m!r} needs a string `user_id`, a string or null `email` and a list or null `teams`"
    if name in ("detectors.json", "workflows.json"):
        return _repeated_ids(doc, name[:-6])
    return None


def _repeated_ids(doc, kind):
    """Links name detectors and workflows by id, so two items with one id would be ambiguous."""
    from .actions import as_id
    seen = Counter(i for i in (as_id(item.get("id")) for item in doc) if i)
    twice = sorted((i for i, n in seen.items() if n > 1), key=_id_key)
    return f"lists {kind} {', '.join(twice)} more than once" if twice else None


def _bundle_file(bundle, name, required):
    """Bundle file `name`, read and shape-checked in one place; None when absent and not required. Every
    problem (missing, a directory, unreadable, bad JSON, wrong shape) is a SourceError naming the file."""
    path = os.path.join(bundle, name)
    if not os.path.lexists(path):
        if required:
            raise SourceError(f"{path} is missing; this bundle is incomplete. Run `dart export {SOURCE_KEY}` again")
        return None
    doc = _load_json(path)
    problem = _shape_problem(name, doc)
    if problem:
        raise SourceError(f"{path} {problem}; run `dart export {SOURCE_KEY}` again")
    return doc


def _load_project_map(path):
    """--project-map FILE (YAML `projects: {slug: service.name}`) -> dict; None when not given."""
    if path is None:
        return None
    import yaml
    try:
        with open(path) as f:
            doc = yaml.safe_load(f)
    except OSError as e:
        raise SourceError(f"--project-map {path}: cannot read it ({e.strerror})") from None
    except yaml.YAMLError as e:
        raise SourceError(f"--project-map {path}: not valid YAML ({e})") from None
    if not isinstance(doc, dict) or set(doc) != {"projects"}:
        raise SourceError(f"--project-map {path}: expected exactly one key, `projects`, mapping each Sentry "
                          "project slug to a Dash0 service.name")
    pmap = doc["projects"]
    if not isinstance(pmap, dict) or not pmap:
        raise SourceError(f"--project-map {path}: `projects` must be a non-empty mapping of project slug to "
                          "service.name")
    for slug, service in pmap.items():
        if not isinstance(slug, str) or not slug or not isinstance(service, str) or not service.strip():
            raise SourceError(f"--project-map {path}: project `{slug}` needs a non-empty service.name string, "
                              f"got {service!r}")
    return dict(pmap)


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
        raise SentryError(f"--project: no Sentry project with slug {', '.join(unknown)}; nothing was written")
    return sorted({by_slug[s] for s in slugs}, key=_id_key)


def _filters(args, project_ids):
    """What limited this export ({} = everything the token can read), so convert can tell partial from full."""
    f = {"dashboard_filter": sorted(args.dashboard_filter or []),
         "dashboard_id": sorted(set(_dashboard_ids(args)), key=_id_key),
         "project": {"slugs": sorted(set(args.project)), "ids": project_ids} if args.project else None,
         "no_dashboards": args.no_dashboards, "no_detectors": args.no_detectors}
    return {k: v for k, v in f.items() if v}


def _check_out(out):
    """Refuse an `out` this export would damage: another tool's bundle, or symlinks at bundle paths."""
    found = core_bundle.foreign_owner(out, SOURCE_KEY)
    if found and found[1] != EXPORT_FILE:
        raise SentryError(f"{out} holds {found[1]} from a {found[0]} export; refusing to write a Sentry bundle "
                         "there (use another --out)")
    ddir = os.path.join(out, DASHBOARDS)
    links = [n for n in (*LIST_FILES, EXPORT_FILE, MARKER, DASHBOARDS) if os.path.islink(os.path.join(out, n))]
    if os.path.isdir(ddir) and DASHBOARDS not in links:
        links += [f"{DASHBOARDS}/{n}" for n in sorted(os.listdir(ddir))
                  if n.endswith(".json") and os.path.islink(os.path.join(ddir, n))]
    if links:
        raise SentryError(f"{out}: {', '.join(links)} is a symlink; an export only replaces files it wrote, "
                         "refusing")
    if os.path.lexists(os.path.join(out, EXPORT_FILE)):
        source = core_bundle.read_source(os.path.join(out, EXPORT_FILE))
        if source != SOURCE_KEY:
            raise SentryError(f"{out}/{EXPORT_FILE} is from source {source!r}, not {SOURCE_KEY!r}; refusing to "
                             "overwrite another export (use another --out)")
    elif not os.path.exists(os.path.join(out, MARKER)) and os.path.isdir(ddir) \
            and any(n.endswith(".json") for n in os.listdir(ddir)):
        raise SentryError(f"{out}/{DASHBOARDS} holds *.json files of unknown origin (no {EXPORT_FILE}, no "
                         f"{MARKER}); refusing to delete them (use another --out)")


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
    info = SourceInfo(key="sentry", display="Sentry", channels_from="alert workflows")

    def add_convert_args(self, sp):
        sp.add_argument("--project-map", metavar="FILE",
                        help="YAML `projects: {<project slug>: <service.name>}`; projects not listed are assumed "
                             "to send service.name = their slug")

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
        lock = core_bundle.acquire_lock(out, SOURCE_KEY)   # core.bundle.LockError is a SourceError
        try:
            _check_out(out)
            bundle = self._fetch(sentry, args)   # {relative path: data}; nothing in `out` touched yet
            core_bundle.clean_stale_staging(out, SOURCE_KEY)
            self._stage_and_publish(bundle, out, with_dashboards=not args.no_dashboards)
        finally:
            lock.release()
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
            raise SentryError(f"unexpected Sentry dashboard id(s) {bad}; nothing was written")
        out = []
        for d in summaries:
            did = str(d["id"])
            out.append((did, _strip(sentry.dashboard(did))))
            print(f"  dashboard {did}  {d.get('title')}")
        return out

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        """Dashboards -> Perses dashboards; detectors -> check rules (uptime: synthetic checks); everything
        else is reported for review.
        The export.json stamp is compared before and after reading, so a bundle an export published into
        meanwhile is refused instead of converted half old, half new."""
        from .detectors import ISSUE, Ctx, alerts, convert_detector, link_alerts, workflow_entry, workflow_role
        before = core_bundle.read_stamp(bundle)
        if before is None:   # cli.check_bundle lets a bundle with neither export.json nor marker through
            raise SourceError(f"{bundle} has no {EXPORT_FILE}, so it is not a complete Sentry bundle; run "
                              f"`dart export {SOURCE_KEY} --out {bundle}`")
        filters = _bundle_file(bundle, EXPORT_FILE, required=True)["filters"]
        opts = SentryOptions(_load_project_map(getattr(args, "project_map", None)))
        result = ConvertResult()
        projects = _bundle_file(bundle, "projects.json", required=False)
        if opts.project_map is not None:
            if projects is None:
                result.messages.append("--project-map not checked against projects: projects.json missing")
            for slug in sorted(set(opts.project_map) - {p.get("slug") for p in projects or []}):
                if projects is not None:
                    result.messages.append(f"--project-map: project `{slug}` is not in projects.json; unused")
        ctx = Ctx(self.info, opts, projects)
        ddir = os.path.join(bundle, DASHBOARDS)
        if filters.get("no_dashboards"):
            result.messages.append("dashboards were not exported (--no-dashboards); none converted")
        elif not os.path.isdir(ddir):   # export always creates it, so its absence is a damaged bundle
            result.messages.append(f"{DASHBOARDS}/ missing from the bundle; no dashboards converted (run export "
                                   "again)")
        else:
            from .dashboards import convert_dashboard
            for name in sorted((n for n in os.listdir(ddir) if n.endswith(".json")), key=lambda n: _id_key(n[:-5])):
                path = os.path.join(ddir, name)
                doc = _load_json(path)
                if not isinstance(doc, dict):
                    raise SourceError(f"{path} is not a dashboard object; run `dart export {SOURCE_KEY}` again")
                result.dashboards.append(convert_dashboard(dict(doc, id=doc.get("id", name[:-5])), ctx))
        if filters.get("project"):
            slugs = ", ".join(filters["project"]["slugs"])
            result.messages.append(f"export limited to projects {slugs} (--project): other projects' monitors and "
                                   "alerts are not in this bundle")
        if filters.get("no_detectors"):
            result.messages.append("monitors and alerts were not exported (--no-detectors); none converted")
        else:
            detectors = _bundle_file(bundle, "detectors.json", required=True)
            workflows = _bundle_file(bundle, "workflows.json", required=True)
            members = _bundle_file(bundle, "members.json", required=False)
            teams = _bundle_file(bundle, "teams.json", required=False)
            for name, scope, doc in (("members.json", "member:read", members), ("teams.json", "team:read", teams)):
                if doc is None:
                    result.messages.append(f"{name} not in the bundle (the token lacked {scope}): email actions "
                                           "to users and teams are unresolved")
            al = alerts(detectors, workflows, members, teams)
            for det in sorted(detectors, key=lambda d: _id_key(d.get("id"))):
                kind, asset = convert_detector(det, ctx)
                link_alerts(asset, det, al)   # every detector entry, uptime included: no action is dropped
                getattr(result, kind).append(asset)
            for wf in sorted(workflows, key=lambda w: _id_key(w.get("id"))):
                if workflow_role(wf, al) == ISSUE:   # a routing workflow lives on as its detectors' channels
                    result.check_rules.append(workflow_entry(wf, al))
        if core_bundle.read_stamp(bundle) != before:
            raise SourceError(f"bundle changed while converting; re-run (an export published into {bundle} "
                              "meanwhile)")
        return result


SOURCE = SentrySource()
