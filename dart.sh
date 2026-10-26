#!/usr/bin/env bash
# Run the CLI from anywhere: ./dart.sh migrate datadog --validate   (output in dash0/datadog/)
# Relative paths (--out, --bundle, --mapping) resolve against your current directory.
HERE="$(cd "$(dirname "$0")" && pwd)"
exec env PYTHONPATH="$HERE${PYTHONPATH:+:$PYTHONPATH}" python3 -W ignore -m dart "$@"
