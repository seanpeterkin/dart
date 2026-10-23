"""Sentry API client (sentry.io SaaS).

Credentials: SENTRY_AUTH_TOKEN, SENTRY_ORG, optional SENTRY_BASE_URL (e.g. https://de.sentry.io; skips
region discovery). Token scopes: org:read, alerts:read, project:read; member:read and team:read are
optional (without them email recipients stay unresolved).
"""
import os
import re
import sys
import time
from urllib.parse import quote, urlparse

import requests

DEFAULT_BASE = "https://sentry.io"
PER_PAGE = 100
BACKOFF = (1, 2, 4, 8)            # seconds between the 5 attempts
RETRY_STATUS = (502, 503, 504)

_LINK = re.compile(r'<[^>]*>((?:\s*;\s*\w+\s*=\s*"[^"]*")*)')
_ATTR = re.compile(r'(\w+)\s*=\s*"([^"]*)"')


class SentryError(Exception):
    pass


def _region_ok(url):
    """Only https on sentry.io or a *.sentry.io subdomain may receive the token."""
    p = urlparse(url)
    host = (p.hostname or "").lower()
    return p.scheme == "https" and not p.username and (host == "sentry.io" or host.endswith(".sentry.io"))


def _next_cursor(link_header):
    """Cursor of the rel="next" entry when it has results="true", else None."""
    for m in _LINK.finditer(link_header or ""):
        attrs = dict(_ATTR.findall(m.group(1)))
        if attrs.get("rel") == "next":
            if attrs.get("results") != "true":
                return None
            if not attrs.get("cursor"):
                raise SentryError("Link header: next page announced without a cursor")
            return attrs["cursor"]
    return None


class Sentry:
    def __init__(self, token=None, org=None, base_url=None, session=None, sleep=time.sleep, clock=time.time):
        self.token = token or os.environ.get("SENTRY_AUTH_TOKEN")
        self.org = org or os.environ.get("SENTRY_ORG")
        if not self.token:
            raise SentryError("SENTRY_AUTH_TOKEN is not set (a Sentry auth token with org:read, alerts:read, "
                              "project:read)")
        if not self.org:
            raise SentryError("SENTRY_ORG is not set (the organization slug)")
        self.base_url = (base_url or os.environ.get("SENTRY_BASE_URL") or "").rstrip("/") or None
        self.session = session or requests.Session()
        self.sleep, self.clock = sleep, clock
        self._api_base = self.base_url

    # ------------------------------------------------------------------ http
    def api_base(self):
        if self._api_base is None:
            org, _ = self._request(f"{DEFAULT_BASE}/api/0/organizations/{quote(self.org, safe='')}/",
                                   {"detailed": "0"}, "org:read")
            region = ((org or {}).get("links") or {}).get("regionUrl")
            if not region:
                print("  warning: Sentry returned no links.regionUrl; using https://sentry.io "
                      "(set SENTRY_BASE_URL for a regional org)", file=sys.stderr)
                region = DEFAULT_BASE
            elif not _region_ok(region):
                raise SentryError(f"refusing regionUrl {region!r}: not an https sentry.io host")
            self._api_base = region.rstrip("/")
        return self._api_base

    def _request(self, url, params, scope):
        headers = {"Authorization": f"Bearer {self.token}"}
        for attempt in range(len(BACKOFF) + 1):
            r = self.session.get(url, headers=headers, params=params, timeout=60)
            if r.status_code < 400:
                return r.json(), r.headers
            if r.status_code != 429 and r.status_code not in RETRY_STATUS:
                raise requests.HTTPError(self._explain(r.status_code, url, scope), response=r)
            if attempt == len(BACKOFF):
                break
            self.sleep(self._delay(r, attempt))
        raise requests.HTTPError(f"Sentry {r.status_code} on {url} after {attempt + 1} attempts", response=r)

    def _delay(self, r, attempt):
        reset = r.headers.get("X-Sentry-Rate-Limit-Reset") if r.status_code == 429 else None
        try:
            return max(1, int(int(reset) - self.clock()) + 1)
        except (TypeError, ValueError):
            return BACKOFF[attempt]

    @staticmethod
    def _explain(status, url, scope):
        if status == 401:
            return f"Sentry 401 on {url}: SENTRY_AUTH_TOKEN is invalid or expired (needs {scope})"
        if status == 403:
            return f"Sentry 403 on {url}: the token lacks the {scope} scope"
        return f"Sentry {status} on {url}"

    def _url(self, path):
        return f"{self.api_base()}/api/0/organizations/{quote(self.org, safe='')}/{path}"

    def _get(self, path, scope="org:read", **params):
        return self._request(self._url(path), params, scope)

    def _paginate(self, path, scope="org:read", **params):
        url, out, seen, cursor = self._url(path), [], set(), None
        while True:
            q = dict(params, per_page=PER_PAGE, **({"cursor": cursor} if cursor else {}))
            page, headers = self._request(url, q, scope)
            if not isinstance(page, list):
                raise SentryError(f"expected a list from {url}, got {type(page).__name__}")
            out.extend(page)
            cursor = _next_cursor(headers.get("Link"))
            if cursor is None:
                return out
            if cursor in seen:
                raise SentryError(f"pagination loop on {url} (cursor {cursor} repeated)")
            seen.add(cursor)

    def _optional(self, path, scope):
        """None when the token may not read this (401/403); [] means readable but empty."""
        try:
            return self._paginate(path, scope)
        except requests.HTTPError as e:
            if e.response is not None and e.response.status_code in (401, 403):
                return None
            raise

    # ------------------------------------------------------------- endpoints
    def dashboards(self):
        return self._paginate("dashboards/")

    def dashboard(self, did):
        return self._get(f"dashboards/{quote(str(did), safe='')}/")[0]

    def detectors(self, projects=None):
        return self._paginate("detectors/", "alerts:read", **({"project": list(projects)} if projects else {}))

    def workflows(self, projects=None):
        return self._paginate("workflows/", "alerts:read", **({"project": list(projects)} if projects else {}))

    def projects(self):
        return self._paginate("projects/", "project:read")

    def members(self):
        return self._optional("members/", "member:read")

    def teams(self):
        return self._optional("teams/", "team:read")
