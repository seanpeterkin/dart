"""Source-neutral rules for HTTP synthetic checks: which request parts are credentials, how a request body
is carried over, and the Dash0 location used when a source's own locations cannot be mapped.

Every source that writes Dash0SyntheticCheck documents uses these, so a credential is recognised the
same way whichever tool it came from.
"""
import base64
import binascii
import json
import re
from urllib.parse import parse_qsl, unquote, urlsplit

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
# Values that are credentials whatever they are called. None matches `{` or a lone word, so a source's
# variable placeholder (Datadog `{{ TOKEN }}`, `Bearer {{ TOKEN }}`) and a value like `Bearer-Monitor/1.0`
# or `Basic tier` are not credentials.
_TOKEN68 = r"[A-Za-z0-9._~+/-]+=*"   # RFC 7235 credential token
# a JWT (`{"alg"...}.{...}.signature`; base64url of a JSON object always starts `eyJ`)
_JWT = re.compile(r"\beyJ[\w-]+\.eyJ[\w-]+\.[\w-]+")
_SECRET_VALUES = (
    # Bearer (RFC 6750) or Token (Django REST, Rails `Token token="..."`) scheme followed by a token
    re.compile(rf'(?i)^\s*(bearer|token)\s+(token=)?"?{_TOKEN68}"?\s*(,|$)'),
    # Digest (RFC 7616) with a response hash: the part derived from the password
    re.compile(r'(?i)^\s*digest\s.*\bresponse\s*=\s*"?[0-9a-f]{32}'),
    _JWT,
)
_JSON_STRING = re.compile(r'"((?:[^"\\]|\\.)*)"')   # a double-quoted string, escapes included
_BASIC = re.compile(rf"(?i)^\s*basic\s+({_TOKEN68})\s*$")   # RFC 7617: base64 of `user:password`


def no_retries():
    """A Dash0 retries block that does not retry (a new dict each time: YAML must not alias it)."""
    return {"kind": "off", "spec": {}}


def secret_in_body(body):
    """Whether a request body holds a credential: a credential field (`"token": ...`, `password=...`), a JWT
    anywhere, or a whole body, JSON string or form value that is one (`"Bearer ..."`, `x=Basic+...`). Bodies
    are free text, so a scheme credential counts only as a whole value: `Bearer of good news` is not one."""
    if not body:
        return False
    if _SECRET_FIELD.search(body):
        return True
    # the whole body first: secret_value finds a JWT anywhere in it
    values = [body, *map(_json_string, _JSON_STRING.finditer(body)), *(v for _, v in parse_qsl(body))]
    return any(secret_value(v) for v in values)


def _json_string(match):
    """The text of a _JSON_STRING match, escapes decoded (`\\/` in a token); as written if not valid JSON."""
    try:
        return json.loads(match.group(0))
    except ValueError:
        return match.group(1)


def credential_note(where):
    """The report note for a credential that cannot be injected by Terraform (nothing holding it is written)."""
    return f"{where} contains a credential; recreate the check by hand and keep the secret out of version control"


def secret_headers_note(names):
    """The report note for credential headers left blank in the YAML and injected by Terraform."""
    return (f"header{'s' if len(names) > 1 else ''} {', '.join(f'`{h}`' for h in names)} not exported; "
            "the check stays disabled until the values are set in the Terraform variable "
            "`synthetic_check_headers` (or in the YAML before `dash0 apply`)")


def secret_value(value):
    """Whether a header, query, path or body value is a credential by its shape alone (`Bearer ...`, a JWT)."""
    if not isinstance(value, str) or not value:
        return False
    basic = _BASIC.match(value)
    if basic:   # only `user:password` decodes with a colon, so `Basic tier` is not a credential
        token = basic.group(1).rstrip("=")
        try:
            return b":" in base64.b64decode(token + "=" * (-len(token) % 4), validate=True)
        except (binascii.Error, ValueError):   # not base64 (`-`, `_`, `.`, `~`): not RFC 7617 credentials
            return False
    return any(p.search(value) for p in _SECRET_VALUES)


def redact_url(url, keep=None):
    """The URL with userinfo, credential path segments, query values and fragment replaced, for the report; and
    whether any were found. A query or fragment value matching `keep` (a source's variable placeholder) is not a
    credential."""
    try:
        parts = urlsplit(url or "")
    except ValueError:
        return url, False
    found = False
    netloc = parts.netloc
    if "@" in netloc:
        netloc, found = "REDACTED@" + netloc.rsplit("@", 1)[1], True
    path = parts.path.split("/")
    for i, seg in enumerate(path):
        if secret_value(unquote(seg)):
            path[i], found = "REDACTED", True

    def secret_param(k, v):
        return ((SECRET_NAME.search(k) and v) or secret_value(v)) and not (keep and keep.fullmatch(v))

    query = []
    for k, v in parse_qsl(parts.query, keep_blank_values=True):
        if secret_param(k, v):
            v, found = "REDACTED", True
        query.append(f"{k}={v}")
    fragment = parts.fragment
    # an OAuth implicit-flow fragment (`#access_token=...&state=...`) or a bare JWT: replaced whole
    if _JWT.search(unquote(fragment)) or any(secret_param(k, v) for k, v in parse_qsl(fragment)):
        fragment, found = "REDACTED", True
    if not found:
        return url, False
    return parts._replace(netloc=netloc, path="/".join(path), query="&".join(query), fragment=fragment).geturl(), True


def redact_headers(pairs):
    """(headers, secret names) for (name, value) pairs, in the order given: a credential header (by name or
    by value) keeps its name and gets an empty value, so its secret never reaches the YAML."""
    headers, secret = [], []
    for k, v in pairs:
        if SECRET_NAME.search(k) or secret_value(v):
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
