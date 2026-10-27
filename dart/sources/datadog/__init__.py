"""Datadog source: dashboards, monitors and HTTP synthetic tests.

Credentials: DD_SITE, DD_API_KEY, DD_APP_KEY (read-only scopes are enough).
"""
import json
import os
import re
import sys

from ...core.model import Asset, ConvertResult, SourceInfo
from ...core.report import JSON_NAME
from ..base import Source
from ..sentry import EXPORT_FILE, LOCK_FILE as SENTRY_LOCK, MARKER as SENTRY_MARKER, \
    STAGING_PREFIX as SENTRY_STAGING

SOURCE_KEY = "datadog"
BUNDLE_PATHS = ("dashboards", "monitors.json", "metric-types.json", "synthetics")   # what export writes


def _load_json(path, default=None):
    if default is not None and not os.path.exists(path):
        return default
    with open(path) as f:
        return json.load(f)


def _write_json(path, data, **kw):
    with open(path, "w") as f:
        json.dump(data, f, indent=2, **kw)


def _read_source(path):
    """The `source` an export.json names; None when it names none or cannot be parsed."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):   # a directory, a dangling symlink or unreadable: names no source
        return None
    return doc.get("source") if isinstance(doc, dict) else None


def _check_out(out):
    """Refuse an `out` holding another source's bundle or symlinks at bundle paths, before any fetch or write.

    The Sentry marker is checked on its own: it outlives an interrupted Sentry export, whose export.json
    is written last. A running Sentry export holds only its lock and staging directory until it publishes.
    Any export.json must name this source.
    """
    if os.path.lexists(os.path.join(out, SENTRY_MARKER)):
        raise ValueError(f"{out} holds a 'sentry' bundle ({SENTRY_MARKER}); refusing to overwrite another "
                         "export (use another --out)")
    sentry_run = [n for n in (sorted(os.listdir(out)) if os.path.isdir(out) else [])
                  if n == SENTRY_LOCK or n.startswith(SENTRY_STAGING)]
    if sentry_run:
        raise ValueError(f"{out} holds {', '.join(sentry_run)} from a Sentry export (running, or interrupted); "
                         "refusing to write a Datadog bundle there (use another --out)")
    links = [n for n in BUNDLE_PATHS if os.path.islink(os.path.join(out, n))]
    if links:
        raise ValueError(f"{out}: {', '.join(links)} is a symlink; an export only replaces files it wrote, "
                         "refusing (use another --out)")
    path = os.path.join(out, EXPORT_FILE)
    if os.path.lexists(path):
        source = _read_source(path)
        if source != SOURCE_KEY:
            raise ValueError(f"{path} is from source {source!r}, not {SOURCE_KEY!r}; refusing to overwrite "
                             "another export (use another --out)")


def _monitor_order(mon):
    mid = mon.get("id")
    return (0, int(mid), "") if isinstance(mid, int) or str(mid).isdigit() else (1, 0, str(mid))


def _reset_dir(path):
    os.makedirs(path, exist_ok=True)
    for f in os.listdir(path):
        os.remove(os.path.join(path, f))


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

    def add_convert_args(self, sp):
        sp.add_argument("--mapping", help="YAML overriding tag / host-metric / APM mappings")

    # ------------------------------------------------------------------ export
    def export(self, args, out):
        _check_out(out)
        from .client import Datadog
        dd = Datadog()
        os.makedirs(out, exist_ok=True)
        with open(os.path.join(out, ".gitignore"), "w") as f:
            f.write("# Raw Datadog definitions, secrets included (synthetic test headers, passwords). Never commit.\n*\n")
        _reset_dir(os.path.join(out, "dashboards"))
        summaries = [] if args.no_dashboards else dd.dashboards()
        filters = [f.lower() for f in args.dashboard_filter or []]
        ids = [i.strip() for v in args.dashboard_id or [] for i in v.split(",") if i.strip()]
        if filters or ids:
            # a dashboard is exported when it matches ANY title filter or ANY id
            summaries = [d for d in summaries
                         if d["id"] in ids or any(f in d["title"].lower() for f in filters)]
            for i in sorted(set(ids) - {d["id"] for d in summaries}):
                print(f"  warning: dashboard id {i} not found in Datadog", file=sys.stderr)
        queries = []
        for s in summaries:
            d = dd.dashboard(s["id"])
            _write_json(os.path.join(out, "dashboards", f"{s['id']}.json"), d)
            queries.append(json.dumps(d))
            print(f"  dashboard {s['id']}  {s['title']}")
        mons = [] if args.no_monitors else dd.monitors(args.monitor_tags)
        _write_json(os.path.join(out, "monitors.json"), mons)
        print(f"  {len(mons)} monitors")
        queries += [m.get("query", "") for m in mons]

        names = set()
        for q in queries:
            names.update(re.findall(r"(?:avg|sum|min|max|count|p\d+):([A-Za-z_][\w.]*)\{", q))
            names.update(re.findall(r"(?<![\w.:])([a-z_][\w]*\.[\w.]+)\{", q))
        types = {}
        for n in sorted(names):
            meta = dd.metric_metadata(n)
            if meta.get("type"):
                types[n] = meta["type"]
        _write_json(os.path.join(out, "metric-types.json"), types, sort_keys=True)
        print(f"  metadata for {len(types)}/{len(names)} metrics")
        self._export_synthetics(dd, args, out)

    def _export_synthetics(self, dd, args, out):
        sdir = os.path.join(out, "synthetics")
        _reset_dir(sdir)
        if args.no_synthetics:
            return
        tests = dd.synthetic_tests()
        filters = [f.lower() for f in args.synthetic_filter or []]
        tags = [t.strip() for t in (args.synthetic_tags or "").split(",") if t.strip()]
        if filters:
            tests = [t for t in tests if any(f in t["name"].lower() for f in filters)]
        if tags:
            tests = [t for t in tests if set(tags) <= set(t.get("tags") or [])]
        for t in tests:
            full = dd.synthetic_test(t) if t.get("type") in ("api", "browser") else t
            _write_json(os.path.join(sdir, f"{t['public_id']}.json"), full)
            print(f"  synthetic {t['public_id']}  {t.get('type')}/{t.get('subtype', '-')}  {t['name']}")
        print(f"  {len(tests)} synthetic tests")

    # ----------------------------------------------------------------- convert
    def convert(self, args, bundle):
        from .dashboards import DashboardConverter
        from .mapping import Mapping
        from .monitors import MonitorConverter
        from .synthetics import SyntheticsConverter

        mapping = Mapping(getattr(args, "mapping", None))
        types = _load_json(os.path.join(bundle, "metric-types.json"), {})
        result = ConvertResult()

        ddir = os.path.join(bundle, "dashboards")
        dconv = DashboardConverter(mapping, types, self.info)
        for fn in sorted(os.listdir(ddir)) if os.path.isdir(ddir) else []:
            dd = _load_json(os.path.join(ddir, fn))
            doc, widgets = dconv.convert(dd)
            result.dashboards.append(Asset(name=dd["title"], source_id=str(dd.get("id", "")), doc=doc,
                                           report={"name": dd["title"], "id": dd.get("id"), "widgets": widgets}))

        mconv = MonitorConverter(mapping, types, self.info)
        # by id, so a re-export that lists monitors in another order converts identically (#34)
        for mon in sorted(_load_json(os.path.join(bundle, "monitors.json"), []), key=_monitor_order):
            if mon.get("type") == "synthetics alert":
                # Datadog creates one of these per synthetic test; the test itself is migrated
                result.messages.append(f"monitor `{mon['name']}` belongs to a synthetic test and is migrated with it")
                continue
            doc, entry = mconv.convert(mon)
            result.check_rules.append(Asset(name=mon["name"], source_id=str(mon.get("id", "")), doc=doc,
                                            report=entry, channels=entry.pop("channels")))

        sconv = SyntheticsConverter(self.info)
        sdir = os.path.join(bundle, "synthetics")
        for fn in sorted(os.listdir(sdir)) if os.path.isdir(sdir) else []:
            test = _load_json(os.path.join(sdir, fn))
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
        report = os.path.join(out, JSON_NAME)
        compare(report)
        compare_synthetics(report)


SOURCE = DatadogSource()
