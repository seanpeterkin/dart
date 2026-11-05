"""Source-neutral rules for HTTP synthetic checks: which request parts are credentials, how a request body
is carried over, and the Dash0 location used when a source's own locations cannot be mapped.

Every source that writes Dash0SyntheticCheck documents uses these, so a credential is recognised the
same way whichever tool it came from.
"""
import re
from urllib.parse import parse_qsl, urlsplit

METHODS = ("get", "post", "put", "delete", "head", "patch")   # what a Dash0 HTTP check can send
FALLBACK_LOCATION = "us-north-virginia"   # Dash0 public location used when none can be mapped
MAX_BODY = 2048   # characters of request body carried over

BODY_KINDS = {"application/json": "json", "text/plain": "raw", "text/html": "raw", "text/xml": "raw",
              "application/xml": "raw", "application/x-www-form-urlencoded": "form", "graphql": "graphql",
              "application/graphql": "graphql"}
# Header names, query parameters and body fields whose values are credentials. Their values never reach
# the YAML or the report.
SECRET_NAME = re.compile(r"(?i)^(authorization|proxy-authorization|cookie)$|api[-_]?key|token|secret|auth|"
                         r"passw(or)?d|signature|session")
_SECRET_FIELD = re.compile(r"""(?i)["']?[\w.-]*(api[-_]?key|token|secret|passw(or)?d|authorization)[\w.-]*["']?\s*[:=]""")


def no_retries():
    """A Dash0 retries block that does not retry (a new dict each time: YAML must not alias it)."""
    return {"kind": "off", "spec": {}}


def secret_in_body(body):
    """Whether a request body holds a credential field (`"token": ...`, `password=...`)."""
    return bool(body) and bool(_SECRET_FIELD.search(body))


def credential_note(where):
    """The report note for a credential that cannot be injected by Terraform (nothing holding it is written)."""
    return f"{where} contains a credential; recreate the check by hand and keep the secret out of version control"


def secret_headers_note(names):
    """The report note for credential headers left blank in the YAML and injected by Terraform."""
    return (f"header{'s' if len(names) > 1 else ''} {', '.join(f'`{h}`' for h in names)} not exported; "
            "the check stays disabled until the values are set in the Terraform variable "
            "`synthetic_check_headers` (or in the YAML before `dash0 apply`)")


def redact_url(url, keep=None):
    """The URL with credential query values and userinfo replaced, for the report; and whether any were found.
    A query value matching `keep` (a source's variable placeholder) is not a credential."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return url, False
    found = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc, found = "REDACTED@" + netloc.rsplit("@", 1)[1], True
    query = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if SECRET_NAME.search(k) and v and not (keep and keep.fullmatch(v)):
            v, found = "REDACTED", True
        query.append(f"{k}={v}")
    if not found:
        return url, False
    return parts._replace(netloc=netloc, query="&".join(query)).geturl(), True


def redact_headers(pairs):
    """(headers, secret names) for (name, value) pairs, in the order given: a credential header keeps its
    name and gets an empty value, so its secret never reaches the YAML."""
    headers, secret = [], []
    for k, v in pairs:
        if SECRET_NAME.search(k):
            secret.append(k)
            v = ""
        headers.append({"name": k, "value": str(v)})
    return headers, secret


def body_kind(content_type):
    """The Dash0 body kind for a content type (`application/json; charset=utf-8` -> json); raw if unknown."""
    media = (content_type or "text/plain").split(";")[0].strip().lower()
    return BODY_KINDS.get(media) or ("json" if "json" in media else "raw")


def request_body(content, kind, notes):
    """(Dash0 request body, truncated?): bodies longer than MAX_BODY characters are cut, with a note."""
    truncated = len(content) > MAX_BODY
    if truncated:
        notes.append(f"request body longer than {MAX_BODY} characters was truncated")
        content = content[:MAX_BODY]
    return {"kind": kind, "spec": {"content": content}}, truncated
