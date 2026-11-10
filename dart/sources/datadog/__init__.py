"""Datadog source: dashboards, monitors and HTTP synthetic tests.

Credentials: DD_SITE, and DD_ACCESS_TOKEN (a personal or service access token) or DD_API_KEY + DD_APP_KEY
(read-only scopes are enough).

Bundle: dashboards/<id>.json, monitors.json, metric-types.json, metric-units.json, synthetics/<public_id>.json,
.dart-datadog-bundle (ownership marker), .gitignore (the bundle holds secrets) and export.json:
{"version": 1, "source": "datadog", "filters": {...}}, written last. Export takes a lock in <out>,
fetches everything, stages it in <out>/.dart-datadog-staging-*, then publishes (see core.bundle).
Run-time state (monitor states, modification times) is stripped, so an unchanged configuration
exports byte-identical. Bundles from before export.json existed still convert.
"""
import json
import os
import re
import shutil
import sys
import tempfile

from ...core import bundle as core_bundle
from ...core.bundle import EXPORT_FILE, EXPORT_VERSION
from ...core.model import Asset, ConvertResult, SourceError, SourceInfo
from ...core.report import JSON_NAME
from ..base import Source

SOURCE_KEY = "datadog"
BUNDLE_PATHS = ("dashboards", "monitors.json", "metric-types.json", "metric-units.json", "synthetics")   # what export writes
MARKER = core_bundle.marker(SOURCE_KEY)
STAGING_PREFIX = core_bundle.staging_prefix(SOURCE_KEY)
LIST_DIRS = ("dashboards", "synthetics")
# run-time state, not configuration: top-level keys dropped from exported dashboards, monitors and tests
VOLATILE = frozenset({"created", "created_at", "matching_downtimes", "modified", "modified_at", "overall_state",
                      "overall_state_modified", "state"})
GITIGNORE = "# Raw Datadog definitions, secrets included (synthetic test headers, passwords). Never commit.\n*\n"


def _load_json(path, default=None, kind=None):
    """A bundle file's JSON; a broken or wrongly shaped one is the user's to fix (re-export), not a
    traceback. `kind` (dict / list) is the shape the file must have."""
    if default is not None and not os.path.exists(path):
        return default
    try:
        with open(path, encoding="utf-8-sig") as f:   # a byte-order mark (some editors add one) is not an error
            doc = json.load(f)
    except (OSError, ValueError) as e:
        raise SourceError(f"{path} is not readable JSON ({e}); run `dart export datadog` again") from None
    except RecursionError:
        raise SourceError(f"{path} is nested too deeply to read; run `dart export datadog` again") from None
    if kind is not None and not isinstance(doc, kind):
        raise SourceError(f"{path} should hold a JSON {'object' if kind is dict else 'list'}; run `dart export "
                          "datadog` again")
    return doc


def _json_files(path):
    """The exported *.json files of a bundle directory (`.DS_Store`, notes and the like are ignored)."""
    return sorted(f for f in os.listdir(path) if f.endswith(".json") and not f.startswith(".")
                  and os.path.isfile(os.path.join(path, f))) if os.path.isdir(path) else []


def _unwrap(mon):
    """A monitor as the monitor API returns it. Datadog's integration packages wrap it:
    `{version, title, tags, description, definition: {name, type, query, ...}}`."""
    if isinstance(mon.get("definition"), dict) and "query" not in mon:
        return {**mon["definition"], **({"id": mon["id"]} if "id" in mon else {})}
    return mon


def _text(v, fallback):
    return v if isinstance(v, str) and v.strip() else fallback


def _strip(doc):
    return {k: v for k, v in doc.items() if k not in VOLATILE} if isinstance(doc, dict) else doc


def _check_out(out):
    """Refuse an `out` holding another source's bundle (or a running export of it), or symlinks at bundle
    paths, before any fetch or write."""
    found = core_bundle.foreign_owner(out, SOURCE_KEY)
    if found and found[1] == EXPORT_FILE:
        raise ValueError(f"{os.path.join(out, EXPORT_FILE)} is from source {found[0]!r}, not {SOURCE_KEY!r}; "
                         "refusing to overwrite another export (use another --out)")
    if found:
        raise ValueError(f"{out} holds {found[1]} from a {found[0]!r} export (finished, running or interrupted); "
                         "refusing to write a Datadog bundle there (use another --out)")
    links = [n for n in BUNDLE_PATHS if os.path.islink(os.path.join(out, n))]
    for d in LIST_DIRS:
        sub = os.path.join(out, d)
        if os.path.isdir(sub) and not os.path.islink(sub):
            links += [f"{d}/{n}" for n in sorted(os.listdir(sub))
                      if n.endswith(".json") and os.path.islink(os.path.join(sub, n))]
    if links:
        raise ValueError(f"{out}: {', '.join(links)} is a symlink; an export only replaces files it wrote, "
                         "refusing (use another --out)")


_SAFE_ID = re.compile(r"^[A-Za-z0-9_-]+$")


def _check_ids(kind, ids):
    """Ids become file names; refuse anything that could leave the bundle directory."""
    bad = sorted(str(i) for i in ids if not _SAFE_ID.match(str(i)))
    if bad:
        raise ValueError(f"unexpected Datadog {kind} id(s) {bad}; nothing was written")


def _monitor_order(mon):
    mid = mon.get("id")
    return (0, int(mid), "") if isinstance(mid, int) or str(mid).isdigit() else (1, 0, str(mid))


def _filters(args):
    """What limited this export ({} = everything the keys can read)."""
    f = {"dashboard_filter": sorted(args.dashboard_filter or []),
         "dashboard_id": sorted({i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()}),
         "monitor_tags": args.monitor_tags, "synthetic_filter": sorted(args.synthetic_filter or []),
         "synthetic_tags": args.synthetic_tags, "no_dashboards": args.no_dashboards,
         "no_monitors": args.no_monitors, "no_synthetics": args.no_synthetics}
    return {k: v for k, v in f.items() if v}


def _remove_file(path):
    if os.path.isfile(path) and not os.path.islink(path):
        os.remove(path)


def _publish(files, stage, out):
    """Move the staged bundle into `out`. export.json is deleted first and written last, so a bundle
    whose publish was interrupted reads as incomplete."""
    _remove_file(os.path.join(out, EXPORT_FILE))
    for name in (MARKER, ".gitignore"):
        os.replace(os.path.join(stage, name), os.path.join(out, name))
    for d in LIST_DIRS:
        os.makedirs(os.path.join(out, d), exist_ok=True)
    for rel in sorted(files):
        if rel != EXPORT_FILE:
            os.replace(os.path.join(stage, rel), os.path.join(out, rel))
    for d in LIST_DIRS:   # files of ours this export no longer produces; anything else is left alone
        sub = os.path.join(out, d)
        for name in os.listdir(sub):
            if name.endswith(".json") and f"{d}/{name}" not in files:
                _remove_file(os.path.join(sub, name))
        core_bundle.fsync_dir(sub)
    core_bundle.fsync_dir(out)
    os.replace(os.path.join(stage, EXPORT_FILE), os.path.join(out, EXPORT_FILE))
    core_bundle.fsync_dir(out)


def _stage_and_publish(files, out):
    stage = tempfile.mkdtemp(prefix=STAGING_PREFIX, dir=out)
    publishing = False
    try:
        for d in LIST_DIRS:
            os.mkdir(os.path.join(stage, d))
        for rel, data in files.items():
            core_bundle.write_json(os.path.join(stage, rel), data)
        with open(os.path.join(stage, MARKER), "w") as f:
            f.write(f"{SOURCE_KEY}\n")
        with open(os.path.join(stage, ".gitignore"), "w") as f:
            f.write(GITIGNORE)
        publishing = True
        _publish(files, stage, out)
    except BaseException:
        if publishing:
            print(f"  error: export interrupted while publishing; {out} is INCOMPLETE ({EXPORT_FILE} is absent). "
                  "Run export again.", file=sys.stderr)
        raise
    finally:
        shutil.rmtree(stage, ignore_errors=True)


class DatadogSource(Source):
    info = SourceInfo(key="datadog", display="Datadog")

    def add_export_args(self, sp):
        sp.add_argument("--dashboard-filter", action="append", metavar="TEXT",
                        help="only dashboards whose title contains TEXT (case-insensitive); repeat for several")
        sp.add_argument("--dashboard-id", action="append", metavar="ID",
                        help="only these dashboard ids (e.g. abc-123-xyz); repeat or comma-separate. "
                             "Combined with --dashboard-filter, a dashboard matching either is exported")
        sp.add_argument("--monitor-tags", help="only monitors with these tags, e.g. team:payments "
                                               "(a monitor must carry all of them)")
        sp.add_argument("--synthetic-filter", action="append", metavar="TEXT",
                        help="only synthetic tests whose name contains TEXT; repeat for several")
        sp.add_argument("--synthetic-tags", help="only synthetic tests with all of these tags, e.g. team:web,env:prod")
        sp.add_argument("--no-dashboards", action="store_true", help="skip dashboards")
        sp.add_argument("--no-monitors", action="store_true", help="skip monitors")
        sp.add_argument("--no-synthetics", action="store_true", help="skip synthetic tests")

    def add_compare_args(self, sp):
        sp.add_argument("--mapping", help="the mapping file used for convert, so value mappings line up the groups")

    def add_convert_args(self, sp):
        sp.add_argument("--mapping", help="YAML overriding tag / host-metric / APM mappings")

    # ------------------------------------------------------------------ export
    def export(self, args, out):
        """Fetch everything, stage it inside `out`, then publish; see the module docstring."""
        created = not os.path.lexists(out)
        os.makedirs(out, exist_ok=True)
        lock = core_bundle.acquire_lock(out, SOURCE_KEY)
        try:
            _check_out(out)
            from .client import Datadog
            files = self._fetch(Datadog(), args)   # {relative path: data}; nothing in `out` touched yet
            core_bundle.clean_stale_staging(out, SOURCE_KEY)
            _stage_and_publish(files, out)
        finally:
            lock.release()
            if created and not os.listdir(out):
                os.rmdir(out)   # a failed first export leaves nothing behind

    def _fetch(self, dd, args):
        files = {}
        summaries = [] if args.no_dashboards else dd.dashboards()
        filters = [f.lower() for f in args.dashboard_filter or []]
        ids = [i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()]
        if filters or ids:
            # a dashboard is exported when it matches ANY title filter or ANY id
            summaries = [d for d in summaries
                         if d["id"] in ids or any(f in d["title"].lower() for f in filters)]
            for i in sorted(set(ids) - {d["id"] for d in summaries}):
                print(f"  warning: dashboard id {i} not found in Datadog", file=sys.stderr)
        _check_ids("dashboard", [s["id"] for s in summaries])
        queries = []
        for s in sorted(summaries, key=lambda x: str(x["id"])):
            d = _strip(dd.dashboard(s["id"]))
            files[f"dashboards/{s['id']}.json"] = d
            queries.append(json.dumps(d))
            print(f"  dashboard {s['id']}  {s['title']}")
        mons = [] if args.no_monitors else sorted((_strip(m) for m in dd.monitors(args.monitor_tags)),
                                                  key=_monitor_order)
        files["monitors.json"] = mons
        print(f"  {len(mons)} monitors")
        queries += [m.get("query", "") for m in mons]

        names = set()
        for q in queries:
            names.update(re.findall(r"(?:avg|sum|min|max|count|p\d+):([A-Za-z_][\w.]*)\{", q))
            names.update(re.findall(r"(?<![\w.:])([a-z_][\w]*\.[\w.]+)\{", q))
        types, units = {}, {}
        for n in sorted(names):
            meta = dd.metric_metadata(n)
            if meta.get("type"):
                types[n] = meta["type"]
            if meta.get("unit"):
                units[n] = meta["unit"]
        files["metric-types.json"] = types
        files["metric-units.json"] = units
        print(f"  metadata for {len(types)}/{len(names)} metrics")
        files.update(self._fetch_synthetics(dd, args))
        files[EXPORT_FILE] = {"version": EXPORT_VERSION, "source": SOURCE_KEY, "filters": _filters(args)}
        return files

    def _fetch_synthetics(self, dd, args):
        if args.no_synthetics:
            return {}
        tests = dd.synthetic_tests()
        filters = [f.lower() for f in args.synthetic_filter or []]
        tags = [t.strip() for t in (args.synthetic_tags or "").split(",") if t.strip()]
        if filters:
            tests = [t for t in tests if any(f in t["name"].lower() for f in filters)]
        if tags:
            tests = [t for t in tests if set(tags) <= set(t.get("tags") or [])]
        _check_ids("synthetic test", [t["public_id"] for t in tests])
        files = {}
        for t in sorted(tests, key=lambda x: x["public_id"]):
            full = dd.synthetic_test(t) if t.get("type") in ("api", "browser") else t
            files[f"synthetics/{t['public_id']}.json"] = _strip(full)
            print(f"  synthetic {t['public_id']}  {t.get('type')}/{t.get('subtype', '-')}  {t['name']}")
        print(f"  {len(tests)} synthetic tests")
        return files

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        from .dashboards import DashboardConverter
        from .mapping import Mapping
        from .monitors import MonitorConverter, parse_handles
        from .synthetics import SyntheticsConverter

        mapping = Mapping(getattr(args, "mapping", None))
        types = _load_json(os.path.join(bundle, "metric-types.json"), {})
        units = _load_json(os.path.join(bundle, "metric-units.json"), {}, kind=dict)
        result = ConvertResult()

        ddir = os.path.join(bundle, "dashboards")
        dconv = DashboardConverter(mapping, types, self.info, units)
        for fn in _json_files(ddir):
            dd = _load_json(os.path.join(ddir, fn), kind=dict)
            title = _text(dd.get("title"), f"Datadog dashboard {dd.get('id', fn[:-5])}")
            doc, widgets = dconv.convert({**dd, "title": title})
            result.dashboards.append(Asset(name=title, source_id=str(dd.get("id", "")), doc=doc,
                                           report={"name": title, "id": dd.get("id"), "widgets": widgets,
                                                   "variables": dict(dconv.variable_matchers)}))

        mconv = MonitorConverter(mapping, types, self.info, units)
        sdir = os.path.join(bundle, "synthetics")
        tests = [(fn, _load_json(os.path.join(sdir, fn), kind=dict)) for fn in _json_files(sdir)]
        test_monitors = {t.get("monitor_id") for _, t in tests if t.get("monitor_id") is not None}
        # by id, so a re-export that lists monitors in another order converts identically (#34)
        mpath, mdir = os.path.join(bundle, "monitors.json"), os.path.join(bundle, "monitors")
        if not os.path.exists(mpath) and os.path.isdir(mdir):   # one file per monitor, as some tools save them
            monitors = [_load_json(os.path.join(mdir, fn), kind=dict) for fn in _json_files(mdir)]
            result.messages.append(f"read {len(monitors)} monitors from {mdir} (no monitors.json)")
        else:
            monitors = _load_json(mpath, [], kind=list)
        if not all(isinstance(m, dict) for m in monitors):
            raise SourceError(f"{mpath} should list monitor objects; run `dart export datadog` again")
        for mon in sorted((_unwrap(m) for m in monitors), key=_monitor_order):
            mon = {**mon, "name": _text(mon.get("name"), f"Datadog monitor {mon.get('id')}")}
            if mon.get("type") == "synthetics alert":
                # Datadog creates one of these per synthetic test; the test itself is migrated
                if tests and (not test_monitors or mon.get("id") in test_monitors):
                    result.messages.append(f"monitor `{mon['name']}` belongs to a synthetic test and is migrated with it")
                    continue
                entry = {"name": mon["name"], "id": mon.get("id"), "type": "synthetics alert",
                         "query": str(mon.get("query") or ""), "status": "manual", "promql": None,
                         "notes": ["its synthetic test is not in the export, so nothing replaces this monitor; "
                                   "export the test too (without --no-synthetics, or with a wider --synthetic-filter)"]}
                result.check_rules.append(Asset(name=mon["name"], source_id=str(mon.get("id", "")), doc=None,
                                                report=entry, channels=parse_handles(mon.get("message"))))
                continue
            doc, entry = mconv.convert(mon)
            result.check_rules.append(Asset(name=mon["name"], source_id=str(mon.get("id", "")), doc=doc,
                                            report=entry, channels=entry.pop("channels")))

        sconv = SyntheticsConverter(self.info)
        for fn, test in tests:
            test = {**test, "name": _text(test.get("name"), f"Datadog synthetic test {test.get('public_id', fn[:-5])}")}
            doc, entry = sconv.convert(test)
            result.synthetic_checks.append(Asset(
                name=test["name"], source_id=str(test.get("public_id", "")), doc=doc, report=entry,
                channels=entry.pop("channels"),
                terraform={"basic_auth": bool(entry.get("needs_password")), "live": bool(entry.get("live")),
                           "secret_headers": entry.get("secret_headers", [])}))
        return result

    # ----------------------------------------------------------------- compare
    def compare(self, args, out):
        from .compare import compare, compare_synthetics
        from .mapping import Mapping
        report = os.path.join(out, JSON_NAME)
        compare(report, Mapping(getattr(args, "mapping", None)))
        compare_synthetics(report)


SOURCE = DatadogSource()
