"""Registry of sources the tool can migrate from: `dart <command> <source>`."""
from .datadog import SOURCE as DATADOG
from .sentry import SOURCE as SENTRY

SOURCES = {s.info.key: s for s in (DATADOG, SENTRY)}


def get(key):
    return SOURCES[key]
