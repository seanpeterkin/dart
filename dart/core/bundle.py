"""Bundles: what `export` writes and `convert` reads, shared by every source.

A bundle is complete only when export.json exists: {"version": 1, "source": <key>, ...}. Export writes
it last, after every other file is in place. While a source exports, the bundle directory also holds
`.dart-<key>-export.lock` and `.dart-<key>-staging-*`, and `.dart-<key>-bundle` marks it as that
source's for good, so an interrupted export is still recognised. Bundles written before export.json
existed are recognised by their files (LEGACY_FILES).
"""
import json
import os
import re
import shutil
import sys

EXPORT_FILE = "export.json"
EXPORT_VERSION = 1
# bundles that predate export.json, recognised by the files their export always wrote
LEGACY_FILES = {"datadog": ("monitors.json", "metric-types.json", "synthetics")}
_DART_ENTRY = re.compile(r"^\.dart-([a-z0-9]+)-(bundle$|export\.lock$|staging-)")


def marker(key):
    return f".dart-{key}-bundle"


def lock_file(key):
    return f".dart-{key}-export.lock"


def staging_prefix(key):
    return f".dart-{key}-staging-"


def write_json(path, data):
    """Deterministic JSON: sorted keys, two-space indent, trailing newline, flushed to disk."""
    with open(path, "w") as f:
        json.dump(data, f, indent=2, sort_keys=True)
        f.write("\n")
        f.flush()
        os.fsync(f.fileno())


def fsync_dir(path):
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


def read_source(path):
    """The `source` an export.json names; None when it names none or cannot be read or parsed."""
    try:
        with open(path) as f:
            doc = json.load(f)
    except (OSError, ValueError):   # a directory, a dangling symlink or unreadable: names no source
        return None
    return doc.get("source") if isinstance(doc, dict) else None


def foreign_owner(path, me):
    """(source, evidence) when `path` holds a bundle, or a running or interrupted export, that is not
    source `me`'s; None when it is `me`'s or nothing says whose it is. `source` is None when export.json
    names no readable source.

    Another source's marker, lock or staging directory counts even beside an export.json naming `me`
    (an export into the wrong directory may have been interrupted). Otherwise export.json decides, and
    without one the legacy file names do."""
    entries = sorted(os.listdir(path)) if os.path.isdir(path) else []
    for name in entries:
        m = _DART_ENTRY.match(name)
        if m and m.group(1) != me:
            return m.group(1), name
    exp = os.path.join(path, EXPORT_FILE)
    if os.path.lexists(exp):
        src = read_source(exp)
        return None if src == me else (src, EXPORT_FILE)
    for key, names in LEGACY_FILES.items():
        found = [n for n in names if os.path.lexists(os.path.join(path, n))]
        if key != me and found:
            return key, ", ".join(found)
    return None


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


def acquire_lock(out, key):
    """One export per `out`: an O_EXCL lock file holding our PID; a dead holder's lock is removed."""
    path = os.path.join(out, lock_file(key))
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
                                   f"delete {path}") from None
            print(f"  note: removing stale lock {path} of pid {pid}, which is gone", file=sys.stderr)
            os.remove(path)
            continue
        with os.fdopen(fd, "w") as f:
            f.write(str(os.getpid()))
        return path
    raise RuntimeError(f"could not take the export lock {path}; delete it if no export is running")


def clean_stale_staging(out, key):
    """Remove staging directories an interrupted export of `key` left behind (the caller holds the lock)."""
    for name in sorted(os.listdir(out)):
        if name.startswith(staging_prefix(key)):
            path = os.path.join(out, name)
            print(f"  note: removing {path} left by an interrupted export", file=sys.stderr)
            shutil.rmtree(path)
