"""
DART (Dashboards, Alerts & Rules -> Terraform): migrate dashboards, alerts and HTTP synthetic
tests to Dash0, as Terraform.

  dart migrate <source> --validate                       export + convert + validate in one go
  dart export  <source> --out bundle/                    download assets from the source tool
  dart convert <source> --bundle bundle/                 write dashboards, check rules, synthetic
                                                             checks, Terraform and a migration report
  dart compare <source>                                  spot-check migrated alerts: source vs Dash0

Converted output goes to dash0/<source>/ (--out DIR to change it); migrate puts the bundle in
<source>-export/ (--bundle DIR), outside the output, because the bundle holds the source's raw
definitions including secrets. Convert refuses a directory that holds another source's output.

Sources: datadog, sentry

Credentials come from the environment or a .env file:
  Datadog: DD_SITE, and DD_ACCESS_TOKEN (personal or service access token) or DD_API_KEY + DD_APP_KEY
  Sentry:  SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL   (sentry.io; read-only scopes)
  Dash0:   DASH0_API_URL, DASH0_AUTH_TOKEN, DASH0_DATASET    (for --validate and compare)
"""
import argparse
import os
import sys

from . import sources
from .core import bundle, writer
from .core.model import SourceError
from .env import load_env


def cmd_export(source, args):
    source.export(args, args.out)


def check_bundle(path, source):
    """Refuse a bundle that is missing, another source's, or left incomplete by an interrupted export."""
    key = source.info.key
    if not os.path.isdir(path):
        raise SourceError(f"no bundle at {path}; run `dart export {key} --out {path}` first (or pass --bundle)")
    found = bundle.foreign_owner(path, key)
    if found:
        owner, evidence = found
        what = "names no source" if owner is None else f"is a `{owner}` bundle"
        raise SourceError(f"{path} {what} ({evidence}), not a `{key}` bundle; convert it with the source that "
                          "exported it, or pass the right --bundle")
    if os.path.lexists(os.path.join(path, bundle.marker(key))) and \
            not os.path.lexists(os.path.join(path, bundle.EXPORT_FILE)):
        raise SourceError(f"{path} is an incomplete `{key}` bundle (no {bundle.EXPORT_FILE}; an export was "
                          f"interrupted); run `dart export {key} --out {path}` again")


def cmd_convert(source, args):
    if os.path.lexists(args.out) and not os.path.isdir(args.out):
        raise SourceError(f"--out {args.out} exists and is not a directory; pass a directory")
    check_bundle(args.bundle, source)
    result = source.convert(args, args.bundle)
    writer.write(result, source.info, args.out, dataset=args.dataset, run_validation=args.validate)


def cmd_migrate(source, args):
    writer.check_target(args.out, source.info)   # fail before a long export, not after it
    out, bundle = os.path.abspath(args.out), os.path.abspath(args.bundle)
    if bundle == out or bundle.startswith(out + os.sep):
        raise SourceError(f"--bundle {args.bundle} is inside --out {args.out}; the bundle holds raw "
                          f"{source.info.display} definitions (secrets included) and must not be committed with the output")
    print(f"Exporting from {source.info.display}")
    source.export(args, args.bundle)
    print("\nConverting")
    cmd_convert(source, args)


def cmd_compare(source, args):
    source.check_compare()
    writer.check_report(args.out, source.info)
    source.compare(args, args.out)


def _convert_args(sp, source):
    sp.add_argument("--dataset", help="Dash0 dataset for the Terraform default (else $DASH0_DATASET)")
    sp.add_argument("--validate", action="store_true",
                    help="run every translated query against Dash0 and test-run each synthetic check once")
    source.add_convert_args(sp)


def build_parser():
    p = argparse.ArgumentParser(prog="dart", description=__doc__,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    commands = p.add_subparsers(dest="cmd", required=True, metavar="command")
    specs = {
        "migrate": "export + convert in one go",
        "export": "download assets from the source tool into a bundle",
        "convert": "turn a bundle into Dash0 YAML, Terraform and a migration report",
        "compare": "evaluate migrated alerts in the source tool and in Dash0, side by side",
    }
    for cmd, help_text in specs.items():
        cp = commands.add_parser(cmd, help=help_text, description=help_text)
        per_source = cp.add_subparsers(dest="source", required=True, metavar="source")
        for key, source in sources.SOURCES.items():
            sp = per_source.add_parser(key, help=f"migrate from {source.info.display}",
                                       description=f"{help_text} ({source.info.display})")
            if cmd == "export":
                sp.add_argument("--out", default=f"{key}-export")
                source.add_export_args(sp)
            elif cmd == "convert":
                sp.add_argument("--bundle", default=f"{key}-export")
                sp.add_argument("--out", default=writer.default_out(key))
                _convert_args(sp, source)
            elif cmd == "migrate":
                sp.add_argument("--out", default=writer.default_out(key), help="the convert output directory")
                sp.add_argument("--bundle", default=f"{key}-export",
                                help="where the export goes; keep it out of version control (it holds secrets)")
                source.add_export_args(sp)
                _convert_args(sp, source)
            else:
                sp.add_argument("--out", default=writer.default_out(key), help="the convert output directory")
                source.add_compare_args(sp)
    return p


def main(argv=None):
    load_env()
    args = build_parser().parse_args(argv)
    handler = {"migrate": cmd_migrate, "export": cmd_export, "convert": cmd_convert, "compare": cmd_compare}[args.cmd]
    try:
        handler(sources.get(args.source), args)
    except (writer.OutputConflict, SourceError) as e:
        raise SystemExit(f"dart: error: {e}") from None


if __name__ == "__main__":
    sys.exit(main())
