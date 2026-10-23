#!/usr/bin/env bash
# Run the CLI from anywhere: ./dd2dash0.sh migrate datadog --out dash0 --validate
# Relative paths (--out, --bundle, --mapping) resolve against your current directory.
HERE="$(cd "$(dirname "$0")" && pwd)"
exec env PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}" python3 -W ignore -m dd2dash0 "$@"
