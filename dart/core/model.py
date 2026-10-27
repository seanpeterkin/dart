"""The contract between a source (reader) and the Dash0 writer."""
from dataclasses import dataclass, field
from typing import List, Optional


class SourceError(Exception):
    """A problem the user can fix (credentials, permissions, a refused directory). The CLI prints the
    message and exits non-zero instead of showing a traceback."""


@dataclass(frozen=True)
class SourceInfo:
    key: str        # machine name: CLI argument, rule group, `migrated_from` label (e.g. "datadog")
    display: str    # human name in folders, reports and Terraform comments (e.g. "Datadog")
    channels_from: str = "alert messages"   # where notification channels were found, as in "found in Datadog alert messages"


@dataclass
class Asset:
    """One migrated (or reported-only) asset.

    `doc` is the Dash0 document to write; None means the asset is listed in the report only.
    `report` is its report entry: name, id, type, status (translated | approximated | manual |
    skipped), notes, plus kind-specific fields (widgets, query/promql, dash0, validation).
    `channels` are notification targets found in the source: {"id", "display", "type", "target"}, where
    `id` is the source's identity for the channel and `display` how the report shows it (a Datadog
    `handle` such as `@slack-ops` serves as both). CHANNEL_TYPES lists the types the writer knows.
    `terraform` holds per-asset Terraform settings (synthetic checks: basic_auth, live, secret_headers).

    check_result() states the report-entry schema the writer relies on.
    """
    name: str
    source_id: str = ""
    doc: Optional[dict] = None
    report: dict = field(default_factory=dict)
    channels: List[dict] = field(default_factory=list)
    terraform: dict = field(default_factory=dict)


@dataclass
class ConvertResult:
    dashboards: List[Asset] = field(default_factory=list)
    check_rules: List[Asset] = field(default_factory=list)
    synthetic_checks: List[Asset] = field(default_factory=list)
    messages: List[str] = field(default_factory=list)   # extra lines printed during convert


STATUSES = ("translated", "approximated", "manual", "skipped")
CHANNEL_TYPES = ("slack", "pagerduty", "opsgenie", "email_v2", "teams", "webhook")


class ContractError(ValueError):
    """A source returned a ConvertResult the writer cannot write: a bug in the source, found before any
    file is written."""


def channel_id(c):
    return c.get("id") or c["handle"]


def channel_display(c):
    return c.get("display") or c.get("handle") or c["id"]


def _check_entry(where, entry, fields, problems):
    for key, kind in fields.items():
        value = entry.get(key) if isinstance(entry, dict) else None
        if key in ("name", "notes") and value is None:
            continue   # the writer fills these in
        if key == "status":
            if value not in STATUSES:
                problems.append(f"{where}: status {value!r} is not one of {', '.join(STATUSES)}")
        elif key.endswith("?"):
            if entry.get(key[:-1]) is not None and not isinstance(entry.get(key[:-1]), kind):
                problems.append(f"{where}: `{key[:-1]}` must be {kind.__name__}")
        elif not isinstance(value, kind):
            problems.append(f"{where}: `{key}` must be {kind.__name__}, got {type(value).__name__}")


_COMMON = {"name": str, "notes": list, "status": str}
_REPORT = {
    "dashboards": {"name": str, "widgets": list},
    "check_rules": {**_COMMON, "type": str, "query": str, "promql?": str},
    "synthetic_checks": {**_COMMON, "type": str},
}
_WIDGET = {"widget": str, "type": str, "status": str, "notes": list, "queries": list}
_QUERY = {"source": str, "promql": str}


def check_result(result):
    """Raise ContractError listing every way `result` breaks the writer's contract (see Asset)."""
    problems = []
    for kind, fields in _REPORT.items():
        for i, a in enumerate(getattr(result, kind)):
            where = f"{kind}[{i}] ({a.name!r})"
            if not isinstance(a.name, str) or not a.name:
                problems.append(f"{where}: name must be a non-empty string")
            if not isinstance(a.report, dict):
                problems.append(f"{where}: report must be a dict")
                continue
            _check_entry(where, a.report, fields, problems)
            if a.doc is not None and not isinstance((a.doc or {}).get("metadata"), dict):
                problems.append(f"{where}: doc needs a `metadata` mapping")
            if kind == "dashboards":
                if a.doc is None:
                    problems.append(f"{where}: a dashboard needs a doc")
                for j, w in enumerate(a.report.get("widgets") or []):
                    _check_entry(f"{where} widget {j}", w, _WIDGET, problems)
                    for k, q in enumerate((w.get("queries") if isinstance(w, dict) else None) or []):
                        _check_entry(f"{where} widget {j} query {k}", q, _QUERY, problems)
            for c in a.channels:
                if not isinstance(c, dict) or not (c.get("id") or c.get("handle")) \
                        or c.get("type") not in CHANNEL_TYPES or not isinstance(c.get("target"), str):
                    problems.append(f"{where}: channel {c!r} needs `id` (or `handle`), a `type` in "
                                    f"{', '.join(CHANNEL_TYPES)} and a string `target`")
    if problems:
        more = f" (and {len(problems) - 10} more)" if len(problems) > 10 else ""
        raise ContractError("the converter produced entries the writer cannot write; nothing was written:\n  "
                            + "\n  ".join(problems[:10]) + more)
