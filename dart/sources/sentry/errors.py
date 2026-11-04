"""Sentry failures a user can fix. Both are SourceErrors, so the CLI prints one line, never a traceback."""
from ...core.model import SourceError


class SentryError(SourceError):
    """A Sentry problem the user can fix (credentials, scopes, a refused --out, an unknown --project)."""


class SentryHTTPError(SentryError):
    """Sentry answered with an HTTP error; `status` is its code (401/403 mean the token may not read this)."""

    def __init__(self, message, status):
        super().__init__(message)
        self.status = status
