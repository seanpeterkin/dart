"""
How Datadog names map back to OpenTelemetry names, and how those appear as
PromQL labels in Dash0.

Defaults match what the Datadog exporter in the OTel Collector does:
  * resource attributes service.name / deployment.environment.name / host.name /
    service.version become the DD tags service / env / host / version
  * every other datapoint attribute keeps its OTel name as the DD tag
  * hostmetrics get remapped to Datadog Agent names (system.cpu.user, ...)
  * the datadog connector turns spans into trace.<operation>.hits/errors/latency

Override any of it with --mapping my-mapping.yaml (same structure as DEFAULTS). Beyond the defaults:
  * a `tags` or `log_fields` entry can be {attribute: ..., values: {datadog value: OTel value}} to
    map values as well as the name (env:production -> k8s.cluster.name="as-ue2-prod")
  * `metric_tags: {metric: {tag: attribute or {attribute, values}}}` overrides `tags` for one metric
  * an `apm_operations` entry can be {kind: SERVER, filters: {label: value}} ("~" prefix = regex), so
    trace.<operation>.* selects that operation's spans instead of every span of the service
  * `apm_unsampled: true` says nothing samples spans (SDK, Collector or Dash0 sampling rules), so the
    trace.* translations that read stored spans (client operations, attributes dash0.spans.red lacks) are
    exact; server operations always read dash0.spans.red
"""
import copy
import re

import yaml

from ...core.promql import anchored, quote, to_label  # noqa: F401  (to_label is re-exported for this source's modules)

DEFAULTS = {
    # DD tag -> OTel attribute key
    "tags": {
        "service": "service.name",
        "env": "deployment.environment.name",
        "host": "host.name",
        "version": "service.version",
        "kube_namespace": "k8s.namespace.name",
        "kube_deployment": "k8s.deployment.name",
        "pod_name": "k8s.pod.name",
        "kube_cluster_name": "k8s.cluster.name",
        "container_name": "container.name",
        "device": "system.device",
    },
    # APM-only tag names (on trace.* metrics)
    "apm_tags": {
        "resource_name": "dash0.operation.name",
        "http.status_code": "http.response.status_code",
        "span.kind": "otel.span.kind",
    },
    # trace.<operation> -> span kind filter
    "apm_operations": {
        "http.server.request": "SERVER",
        "server.request": "SERVER",
        "http.client.request": "CLIENT",
        "client.request": "CLIENT",
        "grpc.server": "SERVER",
        "grpc.client": "CLIENT",
    },
    # DD Agent-style host metric -> OTel hostmetrics
    # kind: gauge (default) | counter ; scale multiplies ; filters add matchers ("~" prefix = regex)
    # expr: full PromQL template; {by} {filters} {agg} are substituted
    "host_metrics": {
        # Dash0 stores hostmetrics with current semconv attribute names (cpu.mode,
        # system.memory.state, ...) even when the collector emits legacy `state`.
        "system.cpu.user": {"otel": "system.cpu.utilization", "filters": {"cpu_mode": "user"}, "scale": 100},
        "system.cpu.system": {"otel": "system.cpu.utilization", "filters": {"cpu_mode": "system"}, "scale": 100},
        "system.cpu.idle": {"otel": "system.cpu.utilization", "filters": {"cpu_mode": "idle"}, "scale": 100},
        "system.cpu.iowait": {"otel": "system.cpu.utilization", "filters": {"cpu_mode": "wait"}, "scale": 100},
        "system.cpu.stolen": {"otel": "system.cpu.utilization", "filters": {"cpu_mode": "steal"}, "scale": 100},
        "system.load.1": {"otel": "system.cpu.load_average.1m"},
        "system.load.5": {"otel": "system.cpu.load_average.5m"},
        "system.load.15": {"otel": "system.cpu.load_average.15m"},
        # bytes: Datadog has these in bytes from the Datadog exporter but in MiB (memory, swap) or KiB (disk)
        # from the Datadog Agent; the unit comes from the export's metric metadata (metric-units.json)
        "system.mem.total": {"expr": '{agg} by ({by}) (sum by (host_name{,by}) ({otel_metric_name="system.memory.usage"{filters}}))', "bytes": True},
        "system.mem.used": {"otel": "system.memory.usage", "filters": {"system_memory_state": "used"}, "bytes": True},
        "system.mem.free": {"otel": "system.memory.usage", "filters": {"system_memory_state": "free"}, "bytes": True},
        "system.mem.usable": {"expr": '{agg} by ({by}) (sum by (host_name{,by}) ({otel_metric_name="system.memory.usage", system_memory_state=~"free|cached|buffered"{filters}}))', "bytes": True},
        "system.mem.pct_usable": {"expr": '{agg} by ({by}) (sum by (host_name{,by}) ({otel_metric_name="system.memory.usage", system_memory_state=~"free|cached|buffered"{filters}}) / sum by (host_name{,by}) ({otel_metric_name="system.memory.usage"{filters}}))'},
        "system.net.bytes_rcvd": {"otel": "system.network.io", "filters": {"system_network_direction": "receive"}, "kind": "counter"},
        "system.net.bytes_sent": {"otel": "system.network.io", "filters": {"system_network_direction": "transmit"}, "kind": "counter"},
        "system.disk.in_use": {"expr": '{agg} by ({by}) (sum by (host_name, system_device{,by}) ({otel_metric_name="system.filesystem.usage", system_filesystem_state="used"{filters}}) / sum by (host_name, system_device{,by}) ({otel_metric_name="system.filesystem.usage"{filters}}))'},
        "system.disk.used": {"otel": "system.filesystem.usage", "filters": {"system_filesystem_state": "used"}, "bytes": True},
        "system.disk.free": {"otel": "system.filesystem.usage", "filters": {"system_filesystem_state": "free"}, "bytes": True},
        "system.swap.used": {"otel": "system.paging.usage", "filters": {"system_paging_state": "used"}, "bytes": True},
        "system.swap.free": {"otel": "system.paging.usage", "filters": {"system_paging_state": "free"}, "bytes": True},
        "system.io.r_s": {"otel": "system.disk.operations", "filters": {"system_disk_direction": "read"}, "kind": "counter"},
        "system.io.w_s": {"otel": "system.disk.operations", "filters": {"system_disk_direction": "write"}, "kind": "counter"},
    },
    # Datadog log search facets -> OTel log fields
    "log_fields": {
        "service": "service.name",
        "env": "deployment.environment.name",
        "host": "host.name",
        "source": "telemetry.sdk.language",
    },
    # Datadog lowercases tag values (SKU-003 -> sku-003); match these labels
    # case-insensitively. Resource identity labels are usually lowercase already.
    "case_sensitive_labels": ["service_name", "deployment_environment_name", "host_name", "service_version",
                              "otel_span_kind", "otel_span_status_code"],
    # tag -> attribute for one metric only, e.g. a CloudWatch dimension that means something else elsewhere
    "metric_tags": {},
    # true when every span reaches Dash0 unsampled: trace.* translations that read stored spans are exact
    "apm_unsampled": False,
    "log_status": {
        # the Datadog exporter sends OTel FATAL as `fatal`, which Datadog files as `emergency`
        "error": "ERROR",
        "err": "ERROR",
        "critical": "FATAL", "emergency": "FATAL", "alert": "FATAL",
        "warn": "WARN", "warning": "WARN",
        "info": "INFO", "notice": "INFO",
        "debug": "DEBUG", "trace": "TRACE",
    },
}


def _merge(a, b):
    for k, v in b.items():
        if isinstance(v, dict) and isinstance(a.get(k), dict):
            _merge(a[k], v)
        else:
            a[k] = v
    return a


def _entry(e):
    """A mapping entry -> (attribute or None, {datadog value: OTel value})."""
    if isinstance(e, dict):
        return e.get("attribute"), {str(k).lower(): str(v) for k, v in (e.get("values") or {}).items()}
    return e, {}


def _value_mapper(values):
    """Datadog lowercases tag values, so the lookup is case-insensitive; unknown values pass through."""
    if not values:
        return lambda v: v
    return lambda v: values.get(v.lower(), v)


def _filters(spec):
    """{label or attribute: value} ("~" prefix = regex) -> PromQL matchers."""
    return [f'{to_label(k)}=~{quote(anchored(str(v)[1:]))}' if str(v).startswith("~") else f'{to_label(k)}={quote(str(v))}'
            for k, v in (spec or {}).items()]


class Mapping:
    def __init__(self, path=None):
        self.cfg = copy.deepcopy(DEFAULTS)
        if path:
            with open(path) as f:
                _merge(self.cfg, yaml.safe_load(f) or {})

    def _lookup(self, dd_tag, kind, metric):
        """-> (attribute, values). An entry with `values` but no `attribute` keeps the attribute the tag
        would have without it (the default, or the global entry for a per-metric override)."""
        per_metric = (self.cfg.get("metric_tags") or {}).get(metric) or {}
        if dd_tag in per_metric:
            attr, values = _entry(per_metric[dd_tag])
            return attr or self._lookup(dd_tag, kind, None)[0], values
        if kind == "apm" and dd_tag in self.cfg["apm_tags"]:
            attr, values = _entry(self.cfg["apm_tags"][dd_tag])
            return attr or _entry(DEFAULTS["apm_tags"].get(dd_tag, dd_tag))[0], values
        attr, values = _entry(self.cfg["tags"].get(dd_tag, dd_tag))
        return attr or DEFAULTS["tags"].get(dd_tag, dd_tag), values

    def tag_values(self, dd_tag, kind="otel", metric=None):
        """{datadog value: OTel value} for a tag; {} when only its name is mapped."""
        return self._lookup(dd_tag, kind, metric)[1]

    def attr(self, dd_tag, kind="otel", metric=None):
        return self._lookup(dd_tag, kind, metric)[0] or dd_tag

    def label(self, dd_tag, kind="otel", metric=None):
        return to_label(self.attr(dd_tag, kind, metric))

    def tag(self, dd_tag, kind="otel", metric=None):
        """-> (label, value_mapper)"""
        attr, values = self._lookup(dd_tag, kind, metric)
        lab = to_label(attr or dd_tag)
        if kind == "apm" and dd_tag == "resource_name" and not values:
            return lab, _dd_resource_to_operation
        return lab, _value_mapper(values)

    def case_insensitive(self, label, value):
        return label not in self.cfg["case_sensitive_labels"] and any(c.isalpha() for c in value)

    def host_metric(self, name):
        return self.cfg["host_metrics"].get(name)

    def apm_operation(self, op):
        """-> (span kind or None, [extra matchers]); None when the operation is not mapped at all."""
        e = self.cfg["apm_operations"].get(op)
        if e is None:
            return None
        if isinstance(e, dict):
            return e.get("kind"), _filters(e.get("filters"))
        return e, []

    def apm_operation_spec(self, op):
        """-> (span kind or None, {label: value}) as written in the mapping; None when not mapped."""
        e = self.cfg["apm_operations"].get(op)
        if e is None:
            return None
        if isinstance(e, dict):
            return e.get("kind"), dict(e.get("filters") or {})
        return e, {}

    def apm_span_kind(self, op):
        e = self.apm_operation(op)
        return e[0] if e else None

    def apm_unsampled(self):
        return bool(self.cfg.get("apm_unsampled"))

    def log_field(self, facet):
        facet = facet.lstrip("@")
        return (_entry(self.cfg["log_fields"].get(facet, facet))[0]
                or _entry(DEFAULTS["log_fields"].get(facet, facet))[0] or facet)

    def log_value(self, facet, value):
        return _value_mapper(_entry(self.cfg["log_fields"].get(facet.lstrip("@")))[1])(value)

    def log_status(self, status):
        return self.cfg["log_status"].get(status.lower())


def _dd_resource_to_operation(v):
    """DD normalizes resource names in tags: 'POST /api/x' -> 'post_/api/x'."""
    m = re.match(r"^(get|post|put|patch|delete|head|options)_(/.*)$", v, re.I)
    if m:
        return f"{m.group(1).upper()} {m.group(2)}"
    return v
