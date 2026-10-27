"""
Datadog Synthetics HTTP API tests -> Dash0 synthetic checks (kind Dash0SyntheticCheck).

Dash0 synthetic checks are HTTP checks, so this converts Datadog `api` tests with
subtype `http`. Browser tests are skipped (no Dash0 equivalent yet), and the other
API subtypes (ssl, tcp, dns, icmp, grpc, websocket, udp, multi-step) are reported
for manual follow-up.
"""
import re
from urllib.parse import parse_qsl, urlsplit

from ...core import assets
from ...core.promql import to_label
from .monitors import parse_handles

# Dash0 public locations: be-brussels, uk-london, de-frankfurt, us-oregon,
# us-north-virginia, au-melbourne. Exact metro matches first, then nearest region.
LOCATIONS = {
    "aws:us-east-1": "us-north-virginia", "azure:eastus": "us-north-virginia", "gcp:us-east4": "us-north-virginia",
    "aws:us-west-2": "us-oregon", "gcp:us-west1": "us-oregon",
    "aws:eu-central-1": "de-frankfurt", "gcp:europe-west3": "de-frankfurt", "azure:germanywestcentral": "de-frankfurt",
    "aws:eu-west-2": "uk-london", "gcp:europe-west2": "uk-london", "azure:uksouth": "uk-london",
    "gcp:europe-west1": "be-brussels",
    "aws:ap-southeast-4": "au-melbourne", "azure:australiasoutheast": "au-melbourne",
}
NEAREST = [  # (prefix pattern, dash0 location, human region)
    (r"(us-east|ca-central|eastus|us-central|northamerica)", "us-north-virginia", "US East"),
    (r"(us-west|westus)", "us-oregon", "US West"),
    (r"(eu-west-1|eu-west-3|europe-west1|northeurope|westeurope|francecentral)", "be-brussels", "Western Europe"),
    (r"(eu-west|uk)", "uk-london", "UK"),
    (r"(eu-|europe|germany|switzerland|norway|sweden)", "de-frankfurt", "Central Europe"),
    (r"(ap-southeast-2|australia)", "au-melbourne", "Australia"),
    (r"(sa-east|southamerica|brazil)", "us-north-virginia", "South America"),
    (r"(ap-|asia|japan|india|korea|me-|af-|il-)", "au-melbourne", "Asia Pacific"),
]

STR_OPS = {"is": "is", "isNot": "is_not", "contains": "contains", "doesNotContain": "does_not_contain",
           "matches": "matches", "doesNotMatch": "does_not_match", "isInMoreDaysThan": None}
NUM_OPS = {"is": "is", "isNot": "is_not", "lessThan": "lt", "lessThanOrEqual": "lte",
           "moreThan": "gt", "moreThanOrEqual": "gte"}
BODY_KINDS = {"application/json": "json", "text/plain": "raw", "text/html": "raw", "text/xml": "raw",
              "application/xml": "raw", "application/x-www-form-urlencoded": "form", "graphql": "graphql",
              "application/graphql": "graphql"}
_DD_VAR = re.compile(r"\{\{\s*[A-Z0-9_.]+\s*\}\}")
# Header names, query parameters and body fields whose values are credentials. Their values never reach
# the YAML or the report: headers are injected by Terraform, the rest make the test manual.
_SECRET_NAME = re.compile(r"(?i)^(authorization|proxy-authorization|cookie)$|api[-_]?key|token|secret|auth|"
                          r"passw(or)?d|signature|session")
_SECRET_FIELD = re.compile(r"""(?i)["']?[\w.-]*(api[-_]?key|token|secret|passw(or)?d|authorization)[\w.-]*["']?\s*[:=]""")


def duration(seconds):
    s = int(seconds)
    if s % 3600 == 0:
        return f"{s // 3600}h"
    if s % 60 == 0:
        return f"{s // 60}m"
    return f"{s}s"


def map_locations(dd_locations, notes, flags=None):
    """Dash0 public locations for Datadog locations. `flags` (a set) collects `private` / `approximated`."""
    flags = set() if flags is None else flags
    out = []
    for loc in dd_locations or []:
        if loc.startswith("pl:"):
            notes.append(f"private location `{loc}` needs a Dash0 private location; not mapped")
            flags.add("private")
            continue
        d0 = LOCATIONS.get(loc)
        if not d0:
            for pat, cand, region in NEAREST:
                if re.search(pat, loc):
                    d0 = cand
                    notes.append(f"`{loc}` has no Dash0 location in the same metro; using `{cand}` ({region})")
                    flags.add("approximated")
                    break
        if not d0:
            notes.append(f"unknown location `{loc}`; using `us-north-virginia`")
            flags.add("approximated")
            d0 = "us-north-virginia"
        if d0 not in out:
            out.append(d0)
    return out or ["us-north-virginia"]


def redact_url(url):
    """The URL with credential query values and userinfo replaced, for the report; and whether any were found."""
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
        if _SECRET_NAME.search(k) and v and not _DD_VAR.fullmatch(v):
            v, found = "REDACTED", True
        query.append(f"{k}={v}")
    if not found:
        return url, False
    return parts._replace(netloc=netloc, query="&".join(query)).geturl(), True


def convert_assertion(a, notes):
    t, op, target = a.get("type"), a.get("operator"), a.get("target")
    if t == "statusCode":
        o = NUM_OPS.get(op)
        if o:
            return {"kind": "status_code", "spec": {"operator": o, "value": str(target)}}
    elif t == "responseTime":
        # Dash0 timing assertions accept only lte / gte; Datadog's strict bounds shift by 1 ms
        ms = int(target)
        o, ms = {"lessThan": ("lte", ms - 1), "lessThanOrEqual": ("lte", ms),
                 "moreThan": ("gte", ms + 1), "moreThanOrEqual": ("gte", ms)}.get(op, (None, ms))
        if o:
            return {"kind": "timing", "spec": {"type": "total", "operator": o, "value": f"{ms}ms"}}
    elif t == "header":
        o = STR_OPS.get(op)
        if o:
            return {"kind": "response_header", "spec": {"key": a.get("property", ""), "operator": o, "value": str(target)}}
    elif t == "body" and op == "validatesJSONPath":
        tgt = target or {}
        path = tgt.get("jsonPath", "")
        path = path if path.startswith("$") else "$." + path.lstrip(".")
        o = STR_OPS.get(tgt.get("operator"), None) or NUM_OPS.get(tgt.get("operator"))
        if o:
            return {"kind": "json_body", "spec": {"jsonPath": path, "operator": o, "value": str(tgt.get("targetValue", ""))}}
    elif t == "body":
        o = STR_OPS.get(op)
        if o:
            return {"kind": "text_body", "spec": {"operator": o, "value": str(target)}}
    elif t == "certificate":
        return {"kind": "ssl_certificate", "spec": {"value": f"{int(target)}d"}}
    notes.append(f"assertion `{t} {op}` has no Dash0 equivalent and was dropped")
    return None


class SyntheticsConverter:
    def __init__(self, source):
        self.source = source

    def convert(self, test):
        """-> (doc or None, report entry)"""
        name = test.get("name", "untitled")
        ttype, sub = test.get("type"), test.get("subtype", "http")
        url, secret_url = redact_url((test.get("config") or {}).get("request", {}).get("url"))
        entry = {"name": name, "id": test.get("public_id"), "type": f"{ttype}/{sub}" if ttype == "api" else ttype,
                 "status": "translated", "notes": [], "channels": parse_handles(test.get("message")), "url": url}
        if ttype == "browser":
            entry["status"] = "skipped"
            entry["notes"].append("browser tests are not supported by Dash0 synthetic checks yet; skipped")
            return None, entry
        if ttype != "api" or sub != "http":
            entry["status"] = "manual"
            entry["notes"].append(f"`{ttype}/{sub}` tests are not supported; Dash0 synthetic checks run HTTP requests")
            return None, entry

        notes = entry["notes"]
        cfg = test.get("config") or {}
        req = cfg.get("request") or {}
        opts = test.get("options") or {}
        if secret_url or (req.get("body") and _SECRET_FIELD.search(req["body"])):
            # A credential in the URL or body cannot be injected by Terraform; write nothing that holds it.
            entry["status"] = "manual"
            where = "the URL" if secret_url else "the request body"
            notes.append(f"{where} contains a credential; recreate the check by hand and keep the secret "
                         "out of version control")
            return None, entry
        flags = set()   # approximated: behaviour differs; manual: needs a person before it can run
        method = (req.get("method") or "GET").lower()
        if method not in ("get", "post", "put", "delete", "head", "patch"):
            notes.append(f"method {method.upper()} not supported; using GET")
            flags.add("approximated")
            method = "get"

        headers, secret_headers = [], []
        # by name, so the output does not depend on the key order of the bundle JSON
        for k, v in sorted((req.get("headers") or {}).items(), key=lambda kv: (kv[0].lower(), kv[0])):
            if _SECRET_NAME.search(k):
                secret_headers.append(k)
                v = ""
            headers.append({"name": k, "value": str(v)})
        if secret_headers:
            # Never write header credentials into YAML that gets committed. Terraform injects them from
            # var.synthetic_check_headers; until then the check is created disabled.
            entry["secret_headers"] = secret_headers
            notes.append(f"header{'s' if len(secret_headers) > 1 else ''} "
                         f"{', '.join(f'`{h}`' for h in secret_headers)} not exported; the check stays disabled "
                         "until the values are set in the Terraform variable `synthetic_check_headers` "
                         "(or in the YAML before `dash0 apply`)")
            flags.add("approximated")

        request = {
            "method": method,
            "url": req.get("url", ""),
            "headers": headers,
            "queryParameters": [],
            "redirects": "follow" if opts.get("follow_redirects", True) else "disabled",
            "tls": {"allowInsecure": bool(opts.get("accept_self_signed") or opts.get("allow_insecure"))},
            "tracing": {"addTracingHeaders": False},
        }
        if req.get("body"):
            kind = BODY_KINDS.get((req.get("bodyType") or "text/plain").lower(), "raw")
            content = req["body"]
            if len(content) > 2048:
                notes.append("request body longer than 2048 characters was truncated")
                flags.add("approximated")
                content = content[:2048]
            request["body"] = {"kind": kind, "spec": {"content": content}}
        auth = req.get("basicAuth") or {}
        if auth.get("username"):
            if auth.get("type", "web") != "web":
                notes.append(f"`{auth.get('type')}` authentication is not supported; set it up by hand")
                flags.add("manual")
            else:
                # Never write the password into YAML that gets committed. Terraform injects it from
                # var.synthetic_check_passwords; until then the check is created disabled.
                request["basicAuthentication"] = {"username": auth["username"], "password": ""}
                entry["needs_password"] = True
                notes.append("basic-auth password is not exported; the check stays disabled until the password "
                             "is set in the Terraform variable `synthetic_check_passwords` (or in the YAML before `dash0 apply`)")
                flags.add("approximated")
        for k in ("certificate", "proxy", "dnsServer"):
            if req.get(k):
                notes.append(f"request `{k}` setting is not supported")
                flags.add("approximated")

        uses_vars = _DD_VAR.search(str(request))
        if uses_vars:
            notes.append(f"uses Datadog global variables (e.g. `{uses_vars.group(0)}`); replace with real values")
            flags.add("manual")

        dd_assertions = cfg.get("assertions") or []
        critical = [x for x in (convert_assertion(a, notes) for a in dd_assertions) if x]
        if len(critical) < len(dd_assertions):
            flags.add("manual")   # a check without all its assertions passes when Datadog's would fail
        if not critical:
            flags.add("manual")
        if not any(x["kind"] == "status_code" for x in critical):
            notes.append("no status code assertion in Datadog; none added")
        retry = opts.get("retry") or {}
        retries = ({"kind": "fixed", "spec": {"attempts": int(retry.get("count", 0)), "delay": f"{int(retry.get('interval', 300))}ms"}}
                   if retry.get("count") else {"kind": "off", "spec": {}})
        if (opts.get("min_location_failed") or 1) > 1:
            notes.append(f"Datadog alerted only when {opts['min_location_failed']} locations failed; Dash0 evaluates each location")
            flags.add("approximated")
        if opts.get("min_failure_duration"):
            notes.append("`min_failure_duration` not carried over; use retries instead")
            flags.add("approximated")
        if test.get("message"):
            notes.append("Datadog notification text is not carried over; Dash0 generates its own synthetic alert text")

        dd_locations = test.get("locations") or []
        locations = map_locations(dd_locations, notes, flags)
        if "private" in flags:
            if all(loc.startswith("pl:") for loc in dd_locations):
                # an internal endpoint probed from the internet fails every run and pages people
                notes.append("every Datadog location is private; created disabled with a placeholder public location")
                entry["private_only"] = True
                flags.add("manual")
            else:
                notes.append("runs from the public locations only")
                flags.add("approximated")
        manual = "manual" in flags
        if manual:
            entry["status"] = "manual"
        elif "approximated" in flags:
            entry["status"] = "approximated"

        labels = {}
        for t in test.get("tags") or []:
            if ":" in t:
                k, v = t.split(":", 1)
                labels[to_label(k)] = v
        doc = assets.synthetic_check(
            self.source, name, request, critical, interval=duration(opts.get("tick_every", 300)),
            locations=locations, retries=retries,
            enabled=(test.get("status", "live") == "live" and not manual and not entry.get("needs_password")
                     and not secret_headers),
            labels=labels, source_id=test.get("public_id", ""))
        entry["live"] = test.get("status", "live") == "live" and not manual
        entry["dash0"] = {"interval": doc["spec"]["schedule"]["interval"],
                          "locations": doc["spec"]["schedule"]["locations"], "assertions": len(critical)}
        return doc, entry
