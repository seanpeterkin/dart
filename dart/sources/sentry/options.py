"""Sentry convert options, and the one place a Sentry project becomes a Dash0 service.name filter.

Sentry assigns events to a project by DSN, not by service.name, so every project-scoped item is
approximated, whether the service name came from --project-map or is assumed equal to the slug.
"""
from dataclasses import dataclass
from typing import Dict, List, Optional, Sequence, Tuple, Union

from ...core.eventquery import Filter

SERVICE_KEY = "service.name"


@dataclass(frozen=True)
class SentryOptions:
    project_map: Optional[Dict[str, str]] = None   # project slug -> service.name; None = identity


def project_filter(slugs: Union[str, Sequence[str]], opts: SentryOptions, op: str = "is") -> Tuple[Filter, str]:
    """A service.name filter for one or more project slugs, plus the note explaining the assumption."""
    slugs = [slugs] if isinstance(slugs, str) else list(slugs)
    pmap = opts.project_map or {}
    services, parts = [], []
    for s in slugs:
        if s in pmap:
            services.append(pmap[s])
            parts.append(f"service.name `{pmap[s]}` from --project-map for project `{s}`")
        else:
            services.append(s)
            parts.append(f"assumed service.name = project slug `{s}`")
    return Filter(SERVICE_KEY, op, tuple(dict.fromkeys(services))), "; ".join(parts)


def resolve_project(project_id, projects: Optional[List[dict]]) -> Tuple[Optional[str], Optional[str]]:
    """(slug, None) for a numeric project id, or (None, note) when it cannot be resolved.

    `projects` is the bundle's projects.json; None means it was not exported, which is a different
    problem from an id that is not in it."""
    pid = str(project_id)
    if projects is None:
        return None, f"project {pid} cannot be resolved: projects not exported (projects.json missing)"
    for p in projects:
        if str(p.get("id")) == pid and p.get("slug"):
            return p["slug"], None
    return None, f"project {pid} not in projects.json"
