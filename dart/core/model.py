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


@dataclass
class Asset:
    """One migrated (or reported-only) asset.

    `doc` is the Dash0 document to write; None means the asset is listed in the report only.
    `report` is its report entry: name, id, type, status (translated | approximated | manual |
    skipped), notes, plus kind-specific fields (widgets, query/promql, dash0, validation).
    `channels` are notification targets found in the source: {"handle", "type", "target"}.
    `terraform` holds per-asset Terraform settings (synthetic checks: basic_auth, live).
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
