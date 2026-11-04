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

try:
    import fcntl
except ImportError:   # Windows
    fcntl = None

from .model import SourceError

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


def read_stamp(path):
    """(inode, mtime_ns) of `path`/export.json, or None when it is absent. A convert compares the stamp
    taken before reading a bundle with the one after: an export that published in between replaced
    export.json (a new file, so a new inode), and the files read may mix two exports."""
    try:
        st = os.stat(os.path.join(path, EXPORT_FILE))
    except FileNotFoundError:
        return None
    return st.st_ino, st.st_mtime_ns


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
        return True   # the process exists but belongs to someone else
    return True


class LockError(SourceError):
    """Another export holds the bundle directory (or its lock cannot be taken): the user's to resolve."""


class ExportLock:
    """One export per bundle directory. Release with release() (idempotent).

    On POSIX the lock is an flock on the lock file: the kernel drops it when the holder exits, so a crash,
    or Ctrl-C before the PID is written, never leaves a lock that blocks later runs, and two processes
    cannot both take over a dead holder's file. The file still records the holder's PID for messages.
    Elsewhere an O_EXCL lock file holding the PID is used, and a dead holder's file is removed."""

    def __init__(self, out, key):
        self.path = os.path.join(out, lock_file(key))
        self.fd = None
        if fcntl is not None:
            self._flock()
        else:
            self._exclusive_create()

    def _holder(self):
        try:
            with open(self.path) as f:
                return int(f.read().strip())
        except (OSError, ValueError):
            return None

    def _busy(self, pid):
        return LockError(f"another export into {os.path.dirname(self.path)} is running (lock {self.path}, "
                            f"pid {pid}); if none is, delete {self.path}")

    def _flock(self):
        for _ in range(10):
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR, 0o644)
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                os.close(fd)
                raise self._busy(self._holder()) from None
            try:   # the file may have been released (unlinked) between our open and our flock: retry
                same = os.fstat(fd).st_ino == os.stat(self.path).st_ino
            except FileNotFoundError:
                same = False
            if not same:
                os.close(fd)
                continue
            old = self._holder()
            if old is not None and old != os.getpid():
                print(f"  note: taking over the stale lock {self.path} of pid {old}, which no longer holds it",
                      file=sys.stderr)
            os.ftruncate(fd, 0)
            os.write(fd, str(os.getpid()).encode())
            self.fd = fd
            return
        raise LockError(f"could not take the export lock {self.path}; delete it if no export is running")

    def _exclusive_create(self):
        for _ in range(2):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o644)
            except FileExistsError:
                pid = self._holder()
                if pid is None or _pid_alive(pid):
                    raise self._busy(pid) from None
                print(f"  note: removing stale lock {self.path} of pid {pid}, which is gone", file=sys.stderr)
                os.remove(self.path)
                continue
            with os.fdopen(fd, "w") as f:
                f.write(str(os.getpid()))
            return
        raise LockError(f"could not take the export lock {self.path}; delete it if no export is running")

    def release(self):
        try:
            os.remove(self.path)   # while still holding it, so nobody locks the file we are deleting
        except FileNotFoundError:
            pass   # already gone; never hide the error that is being propagated
        if self.fd is not None:
            os.close(self.fd)   # drops the flock
            self.fd = None


def acquire_lock(out, key):
    return ExportLock(out, key)


def clean_stale_staging(out, key):
    """Remove staging directories an interrupted export of `key` left behind (the caller holds the lock).
    A file or symlink with that name is not ours to remove recursively, so it is left alone."""
    for name in sorted(os.listdir(out)):
        path = os.path.join(out, name)
        if name.startswith(staging_prefix(key)) and os.path.isdir(path) and not os.path.islink(path):
            print(f"  note: removing {path} left by an interrupted export", file=sys.stderr)
            shutil.rmtree(path)
