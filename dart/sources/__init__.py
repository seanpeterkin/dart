"""Registry of sources the tool can migrate from: `dart <command> <source>`."""
from .datadog import SOURCE as DATADOG

SOURCES = {s.info.key: s for s in (DATADOG,)}


def get(key):
    return SOURCES[key]
