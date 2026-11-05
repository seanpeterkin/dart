"""Sentry uptime detectors -> Dash0 synthetic checks (seanpeterkin/dart#14, phase C2).

Reads the detector's `dataSources[0].queryObj` (the uptime subscription: url, method, headers, body,
intervalSeconds, timeoutMs, traceSampling, assertion) and `config` (downtime/recovery thresholds, mode,
environment). Credentials are recognised by core.synthetics and never written; credential headers are left
blank and injected by Terraform from `var.synthetic_check_headers`, as for Datadog. A missing or unreadable
request field makes the check manual with no document; an assertion Dash0 cannot express makes it
manual and disabled, because a check missing one of Sentry's conditions would pass where Sentry fails.
"""
from ...core import assets
from ...core import synthetics as core
from ...core.model import Asset
from .detectors import _name, _query_obj
from .fields import APPROXIMATED, MANUAL, TRANSLATED
from .query import worse

TYPE = "uptime"
MODE_MANUAL, MODE_AUTO_ACTIVE = 1, 3   # Sentry UptimeMonitorMode
LOCATIONS = [core.FALLBACK_LOCATION]   # Q3 (seanpeterkin/dart#14): one location, as for unmappable Datadog ones
REGIONS_NOTE = (f"Sentry picks check regions itself and they are not in the export; runs from "
                f"`{core.FALLBACK_LOCATION}` only")
DEFAULT_NOTE = "Sentry default 2xx success criterion made explicit (verify)"
# Sentry comparison -> Dash0 operator. `always` is dropped on a status code (any status passes); on a JSON
# path or a header it still needs the path or header to exist, which Dash0 cannot express.
_CMP = {"equals": "is", "not_equal": "is_not", "less_than": "lt", "greater_than": "gt"}
_HEADER_CMP = {"equals": "is", "not_equal": "is_not"}
# queryObj fields the converter reads and the types it can use; absent (missing or null) passes here
_FIELDS = (("url", str), ("method", str), ("intervalSeconds", int), ("timeoutMs", int), ("headers", list),
           ("body", str), ("traceSampling", bool), ("assertion", dict))


class _Untranslatable(Exception):
    """An assertion Dash0 cannot express; the message is the report note."""


def _fits(value, kind):
    return isinstance(value, kind) and (kind is bool or not isinstance(value, bool))


def _shape_error(det, qo):
    """The first field the converter reads that has a type it cannot use, as a note; None when all fit."""
    if det.get("config") is not None and not isinstance(det.get("config"), dict):
        return f"`config` is {type(det['config']).__name__}, expected an object"
    for key, kind in _FIELDS:
        v = qo.get(key)
        if v is not None and not _fits(v, kind):
            return f"`queryObj.{key}` is {type(v).__name__}, expected {kind.__name__}"
    for i, h in enumerate(qo.get("headers") or []):
        if not (isinstance(h, list) and len(h) == 2 and all(isinstance(x, str) for x in h)):
            return f"`queryObj.headers[{i}]` is not a [name, value] pair of strings"
    return None


def _cmp(node, key="operator"):
    op = node.get(key)
    return op.get("cmp") if isinstance(op, dict) else None


def _literal(operand, tag):
    """The value of a literal operand ({tag: "literal", "value": ...}); _Untranslatable otherwise."""
    if isinstance(operand, dict) and operand.get(tag) == "literal" and isinstance(operand.get("value"), str):
        return operand["value"]
    shown = operand.get(tag) if isinstance(operand, dict) else operand
    raise _Untranslatable(f"assertion operand `{shown}` has no Dash0 equivalent (only literal values)")


def _operator(cmp, table, what):
    """The Dash0 operator for a comparison; _Untranslatable when there is none."""
    if cmp not in table:
        raise _Untranslatable(f"{what} comparison `{cmp}` has no Dash0 equivalent")
    return table[cmp]


def _assertions(node, out, notes):
    """Flatten an `and` tree into Dash0 critical assertions (appended to `out`); _Untranslatable otherwise."""
    op = node.get("op") if isinstance(node, dict) else None
    if op == "and":
        children = node.get("children")
        if not isinstance(children, list):
            raise _Untranslatable("`and` assertion without children")
        for child in children:
            _assertions(child, out, notes)
    elif op == "status_code_check":
        value = node.get("value")
        if _cmp(node) == "always":
            notes.append("status code assertion that always passes dropped")
            return
        o = _operator(_cmp(node), _CMP, "status code")
        if not isinstance(value, int) or isinstance(value, bool):
            raise _Untranslatable(f"status code {value!r} is not a number")
        out.append({"kind": "status_code", "spec": {"operator": o, "value": str(value)}})
    elif op == "json_path":
        path = node.get("value")
        o = _operator(_cmp(node), _CMP, "JSON path")
        if not isinstance(path, str) or not path:
            raise _Untranslatable("JSON path assertion without a path")
        out.append({"kind": "json_body",
                    "spec": {"jsonPath": path, "operator": o, "value": _literal(node.get("operand"), "jsonpath_op")}})
    elif op == "header_check":
        if _cmp(node, "key_op") != "equals":
            raise _Untranslatable(f"header name comparison `{_cmp(node, 'key_op')}` has no Dash0 equivalent "
                                  "(only equals)")
        key = _literal(node.get("key_operand"), "header_op")
        o = _operator(_cmp(node, "value_op"), _HEADER_CMP, f"header `{key}`")
        out.append({"kind": "response_header",
                    "spec": {"key": key, "operator": o, "value": _literal(node.get("value_operand"), "header_op")}})
    elif op in ("or", "not"):
        raise _Untranslatable(f"`{op}` assertion has no Dash0 equivalent (a check passes only if every "
                              "assertion does)")
    else:
        raise _Untranslatable(f"assertion `{op}` has no Dash0 equivalent")


def convert_uptime(det, ctx) -> Asset:
    """A Sentry uptime detector as a Dash0 synthetic check (`ctx`: detectors.Ctx). Never raises on detector
    content; an asset without a doc is reported only."""
    name, notes = _name(det, "detector")
    qo = _query_obj(det)
    url = qo.get("url")
    shown_url, secret_url = core.redact_url(url) if isinstance(url, str) else (None, False)
    entry = {"name": name, "id": det.get("id"), "type": TYPE, "url": shown_url, "status": TRANSLATED,
             "notes": notes}
    asset = Asset(name=name, source_id=str(det.get("id", "")), report=entry)

    def manual(note):
        entry["status"] = MANUAL
        notes.append(note)
        return asset

    def status(s, note=None):
        entry["status"] = worse(entry["status"], s)
        if note:
            notes.append(note)

    shape = _shape_error(det, qo)
    if shape:
        return manual(shape)
    if not url:
        return manual("url missing from export")
    body = qo.get("body")
    if secret_url or core.secret_in_body(body):
        # a credential in the URL or body cannot be injected by Terraform; write nothing that holds it
        return manual(core.credential_note("the URL" if secret_url else "the request body"))
    method = qo.get("method")
    if not method:
        return manual("method missing from export")
    if method.lower() not in core.METHODS:
        return manual(f"method {method} not supported by Dash0 synthetic checks")
    interval = qo.get("intervalSeconds")
    if interval is None:
        return manual("intervalSeconds missing from export")
    if interval <= 0:
        return manual(f"intervalSeconds {interval} is not a positive number of seconds")

    pairs = qo.get("headers") or []
    headers, secret_headers = core.redact_headers(pairs)
    if secret_headers:
        # blank in the YAML; Terraform injects them from var.synthetic_check_headers and enables the check
        entry["secret_headers"] = secret_headers
        status(APPROXIMATED, core.secret_headers_note(secret_headers))
    trace = qo.get("traceSampling")
    if trace is None:
        notes.append("traceSampling missing from export; tracing headers not added")
    request = {"method": method.lower(), "url": url, "headers": headers, "queryParameters": [],
               "redirects": "follow", "tls": {"allowInsecure": False}, "tracing": {"addTracingHeaders": trace is True}}
    if body:
        ctype = next((v for k, v in pairs if k.lower() == "content-type"), None)
        request["body"], truncated = core.request_body(body, core.body_kind(ctype), notes)
        if truncated:
            status(APPROXIMATED)

    critical = []
    timeout = qo.get("timeoutMs")
    if timeout is None:
        notes.append("timeout not exported")
    elif timeout > 0:
        critical.append({"kind": "timing", "spec": {"type": "total", "operator": "lte", "value": f"{timeout}ms"}})
    else:
        notes.append(f"timeoutMs {timeout} is not a positive number; no timing assertion added")
    tree = qo.get("assertion")
    if tree is None:
        critical += [{"kind": "status_code", "spec": {"operator": "gte", "value": "200"}},
                     {"kind": "status_code", "spec": {"operator": "lt", "value": "300"}}]
        status(APPROXIMATED, DEFAULT_NOTE)
    else:
        try:
            if "root" not in tree:
                raise _Untranslatable("assertion has no `root`")
            _assertions(tree["root"], critical, notes)
        except _Untranslatable as e:
            status(MANUAL, f"{e}; the check is created disabled")
    if not critical:
        status(MANUAL, "no assertion left to run")

    status(APPROXIMATED, REGIONS_NOTE)
    config = det.get("config") or {}
    for key, what, verb in (("downtimeThreshold", "failures", "alerts on the first failed run"),
                            ("recoveryThreshold", "successes", "resolves on the first successful run")):
        n = config.get(key)
        if n is None:
            status(APPROXIMATED, f"{key} missing from export; Dash0 {verb}")
        elif not isinstance(n, int) or isinstance(n, bool) or n < 1:
            status(APPROXIMATED, f"{key} {n!r} is not a number of runs; Dash0 {verb}")
        elif n > 1:
            status(APPROXIMATED, f"Sentry waited for {n} consecutive {what}; Dash0 {verb}")
    mode = config.get("mode")
    if mode == MODE_AUTO_ACTIVE:
        entry["auto_detected"] = True
        notes.append("auto-detected by Sentry")
    elif mode is None:
        notes.append("mode missing from export")
    elif mode != MODE_MANUAL:
        notes.append(f"Sentry uptime mode {mode!r} is neither manual (1) nor auto-detected (3)")
    env = config.get("environment")
    if env:
        notes.append(f"Sentry environment `{env}` not carried over (Dash0 synthetic checks have no environment)")

    enabled = det.get("enabled")
    if enabled is False:
        notes.append("disabled in Sentry")
    elif enabled is not True:
        status(APPROXIMATED, "enabled state missing from export; created disabled")
    live = enabled is True and entry["status"] != MANUAL
    doc = assets.synthetic_check(ctx.source, name, request, critical, interval=assets.duration(interval),
                                 locations=list(LOCATIONS), retries=core.no_retries(),
                                 enabled=live and not secret_headers, source_id=det.get("id", ""))
    asset.doc = doc
    asset.terraform = {"basic_auth": False, "live": live, "secret_headers": secret_headers}
    entry["dash0"] = {"interval": doc["spec"]["schedule"]["interval"],
                      "locations": doc["spec"]["schedule"]["locations"], "assertions": len(critical)}
    return asset
