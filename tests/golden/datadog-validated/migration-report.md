# Datadog → Dash0 migration report

| | Total | ✅ Translated | 🟡 Approximated | 🔴 Needs review |
|---|---|---|---|---|
| Dashboards | 2 | | | |
| Widgets | 23 | 10 | 5 | 8 |
| Alerts | 12 | 4 | 3 | 5 |
| Synthetic tests | 10 | 4 | 1 | 4 |

Skipped: 1 browser test (Dash0 synthetic checks do not support browser tests yet).

**Validated against Dash0:** 8 queries return data, 4 parse but return no data yet, 10 rejected.

Legend: ✅ same semantics · 🟡 works, small semantic difference noted · 🔴 placeholder created, a human should finish it

## Notification channels

| Channel | Dash0 channel type | Terraform key |
|---|---|---|
| `@oncall@example.com` | email_v2 | `oncall_example_com` |
| `@opsgenie-payments` | opsgenie | `opsgenie_payments` |
| `@pagerduty-checkout-oncall` | pagerduty | `pagerduty_checkout_oncall` |
| `@slack-ops-alerts` | slack | `slack_ops_alerts` |
| `@teams-checkout-channel` | teams | `teams_checkout_channel` |
| `@webhook-incident-bot` | webhook | `webhook_incident_bot` |

Set the secrets in `terraform/terraform.tfvars` (see the `.example`).

## Alerts → check rules

### 🟡 High CPU on {{host.name}}
Datadog (metric alert): `avg(last_5m):avg:system.cpu.user{env:prod} by {host} > 90`  
Dash0: `100 * avg by (host_name) (avg_over_time({otel_metric_name="system.cpu.utilization", cpu_mode="user", deployment_environment_name="prod"}[5m])) > $__threshold` · ✔ returns data  
Channels: `@slack-ops-alerts`, `@pagerduty-checkout-oncall`
- option `notify_no_data=True` not carried over; review in Dash0
- option `renotify_interval=30` not carried over; review in Dash0

### ✅ Checkout error rate
Datadog (query alert): `sum(last_4h):sum:checkout.errors.count{env:prod}.as_count() / sum:checkout.requests.count{env:prod}.as_count() > 0.05`  
Dash0: `(sum (increase({otel_metric_name="checkout.errors.count", deployment_environment_name="prod"}[4h]))) / (sum (increase({otel_metric_name="checkout.requests.count", deployment_environment_name="prod"}[4h]))) > $__threshold` · ✔ returns data  
Channels: `@oncall@example.com`, `@opsgenie-payments`, `@slack-ops-alerts`
- evaluation interval raised to 5m (Dash0 requires it for windows over 70m)

### ✅ Checkout error logs
Datadog (log alert): `logs("service:checkout status:error -\"health check\"").index("*").rollup("count").by("service").last("15m") > 100`  
Dash0: `sum by (service_name) (increase({otel_metric_name="dash0.logs", service_name="checkout", otel_log_severity_range=~"ERROR|FATAL", otel_log_body!~"(?i).*health check.*"}[15m])) > $__threshold` · ∅ no data yet  
Channels: `@webhook-incident-bot`

### ✅ Checkout p95 latency
Datadog (query alert): `percentile(last_10m):p95:trace.http.server.request{service:checkout,env:prod} > 0.5`  
Dash0: `histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", service_name="checkout", deployment_environment_name="prod"}[10m]))) > $__threshold` · ✔ returns data  
Channels: `@teams-checkout-channel`
- read from `dash0.spans.red`, which Dash0 computes from every span it receives before its sampling rules, as Datadog computes `trace.*` metrics. If nothing samples your spans, `apm_unsampled: true` reads the stored spans (`dash0.spans`) instead

### ✅ Order volume drop
Datadog (query alert): `pct_change(avg(last_5m),last_1h):sum:checkout.orders.count{env:prod}.as_count() < -50`  
Dash0: `100 * ((avg_over_time((sum (increase({otel_metric_name="checkout.orders.count", deployment_environment_name="prod"}[1m])))[5m:1m])) - (avg_over_time((sum (increase({otel_metric_name="checkout.orders.count", deployment_environment_name="prod"}[1m] offset 1h)))[5m:1m]))) / (avg_over_time((sum (increase({otel_metric_name="checkout.orders.count", deployment_environment_name="prod"}[1m] offset 1h)))[5m:1m])) < $__threshold` · ✔ returns data  
Channels: `@slack-ops-alerts`

### 🔴 Checkout latency anomaly
Datadog (query alert): `avg(last_15m):anomalies(avg:checkout.queue.depth{env:prod}, 'basic', 2) >= 1`  
Dash0: `avg (avg_over_time({otel_metric_name="checkout.queue.depth", deployment_environment_name="prod"}[15m])) >= $__threshold` · ∅ no data yet
- `anomalies()` (Datadog ML function) has no PromQL equivalent; base query translated, threshold logic needs a human

### 🔴 Payment duration (log measure)
Datadog (log alert): `logs("service:payments").index("*").rollup("avg", "@duration").last("5m") > 2000`  
- log `avg` over a measure has no Dash0 query equivalent; no rule created. Create a log-derived metric (signal to metrics) and alert on that

### 🔴 Unparseable monitor
Datadog (query alert): `avg(last_5m):avg:checkout.latency{env:prod} ** 2 > 1`  
- query not parseable: cannot parse at '* 2'

### 🔴 Checkout composite
Datadog (composite): `1000001 && 1000002`  
Would route to: `@pagerduty-checkout-oncall` (no Dash0 rule created)
- composite monitors combine other monitors; recreate as one PromQL expression with `and`/`or`

### 🔴 Checkout log volume (dashboard range)
Datadog (log alert): `logs("service:checkout").index("*").rollup("count").last("$__range") > 5`  
- query not parseable: log monitor window `$__range` is not a duration

### 🟡 Checkout span errors by endpoint
Datadog (trace-analytics alert): `trace-analytics("service:checkout env:prod status:error").rollup("count").by("resource_name").last("5m") > 20`  
Dash0: `sum by (dash0_operation_name) (increase({otel_metric_name="dash0.spans", service_name="checkout", deployment_environment_name="prod", otel_span_status_code="ERROR"}[5m])) > $__threshold` · ∅ no data yet  
Channels: `@slack-ops-alerts`
- Datadog span queries read indexed spans (its retention filters decide which); Dash0 counts the spans it stores, after its sampling rules, so counts can differ and a count threshold tuned on Datadog's indexed spans may need retuning

### 🟡 Checkout span latency
Datadog (trace-analytics alert): `trace-analytics("service:checkout env:prod").rollup("avg", "@duration").last("10m") > 1500000000`  
Dash0: `1e9 * histogram_avg(sum (rate({otel_metric_name="dash0.spans.duration", service_name="checkout", deployment_environment_name="prod"}[10m]))) > $__threshold` · ✖ bad_data: 1:2: parse error: unexpected identifier
- Datadog span queries read indexed spans (its retention filters decide which); Dash0 counts the spans it stores, after its sampling rules, so counts can differ and a count threshold tuned on Datadog's indexed spans may need retuning
- span duration in nanoseconds, as Datadog's threshold

## Synthetic tests → synthetic checks

| Test | Datadog type | Status | Dash0 schedule | Test run in Dash0 | Notes |
|---|---|---|---|---|---|
| Checkout API health | api/http | 🔴 | every 1m from us-north-virginia, de-frankfurt, au-melbourne | not run: the basic-auth password is not in the YAML | basic-auth password is not exported; the check stays disabled until the password is set in the Terraform variable `synthetic_check_passwords` (or in the YAML before `dash0 apply`)<br>assertion `header isInMoreDaysThan` has no Dash0 equivalent and was dropped<br>Datadog alerted only when 2 locations failed; Dash0 evaluates each location<br>`min_failure_duration` not carried over; use retries instead<br>Datadog notification text is not carried over; Dash0 generates its own synthetic alert text<br>`aws:ap-northeast-1` has no Dash0 location in the same metro; using `au-melbourne` (Asia Pacific)<br>private location `pl:private-fake-0001` needs a Dash0 private location; not mapped<br>runs from the public locations only |
| Orders API with token | api/http | 🟡 | every 1h from uk-london, be-brussels | not run: credential headers are not in the YAML | header `Authorization` not exported; the check stays disabled until the values are set in the Terraform variable `synthetic_check_headers` (or in the YAML before `dash0 apply`)<br>`azure:westeurope` has no Dash0 location in the same metro; using `be-brussels` (Western Europe) |
| Checkout browser flow | browser | ⏭️ |  |  | browser tests are not supported by Dash0 synthetic checks yet; skipped |
| Shop TLS certificate | api/ssl | 🔴 |  |  | `api/ssl` tests are not supported; Dash0 synthetic checks run HTTP requests |
| Status page | api/http | ✅ | every 5m from uk-london | ✖ status code 503 is not 200 |  |
| Search API | api/http | ✅ | every 10m from us-oregon | ✖ request timed out |  |
| Inventory API | api/http | ✅ | every 5m from de-frankfurt | ✔ passed (de-frankfurt, HTTP 200, 124 ms) |  |
| Pricing API | api/http | ✅ | every 5m from us-oregon | ✖ HTTP 400: invalid synthetic check definition |  |
| Internal admin health | api/http | 🔴 | every 5m from us-north-virginia | not run: it runs only from private locations | private location `pl:private-fake-0002` needs a Dash0 private location; not mapped<br>every Datadog location is private; created disabled with a placeholder public location |
| Partner feed | api/http | 🔴 |  |  | the URL contains a credential; recreate the check by hand and keep the secret out of version control |

## Dashboards

### Checkout Service Overview  →  `dashboards/checkout-service-overview.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Host CPU and load | timeseries | ✅ · ✖ bad_data: 1:2: parse error: unexpected identifier · ∅ no data yet |  |
| Order conversion % | query_value | 🟡 · ✖ bad_data: 1:2: parse error: unexpected identifier | ratio over the whole window shown as the mean of per-interval ratios |
| Top endpoints by hits | toplist | ✅ · ✖ bad_data: 1:2: parse error: unexpected identifier | read from `dash0.spans.red`, which Dash0 computes from every span it receives before its sampling rules, as Datadog computes `trace.*` metrics. If nothing samples your spans, `apm_unsampled: true` reads the stored spans (`dash0.spans`) instead |
| p95 latency by service | query_table | ✅ · ✔ returns data (checked without $service) · ✖ bad_data: 1:2: parse error: unexpected identifier (checked without $service) | read from `dash0.spans.red`, which Dash0 computes from every span it receives before its sampling rules, as Datadog computes `trace.*` metrics. If nothing samples your spans, `apm_unsampled: true` reads the stored spans (`dash0.spans`) instead |
| Request duration | heatmap | 🟡 · ✖ bad_data: 1:2: parse error: unexpected identifier | heatmap rendered as p50/p95/p99 lines (Dash0HeatmapChart needs a histogram query) |
| Note | note | ✅  |  |
| Error logs by service | timeseries | ✅ · ✖ bad_data: 1:2: parse error: unexpected identifier |  |
| Avg payment duration (logs) | query_value | 🔴  | log `avg` over a measure has no Dash0 query equivalent; create a log-derived metric (signal to metrics) and chart that |
| Checkout errors | log_stream | ✅  | full-text search "timeout" kept as a body `contains` filter |
| Fleet | hostmap | 🔴  | Host maps have no Dash0 panel; use the Dash0 Infrastructure view (Resources) instead |
| Checkout SLO | slo | 🔴  | SLO widgets need the SLO itself migrated first (dash0_slo resource) |
| Checkout errors | timeseries | 🔴  | query not parseable: cannot parse at '* 2' |
| RUM page views | timeseries | 🔴  | `rum` data source not supported |
| Split by host | split_graph | 🔴  | widget type `split_graph` is not supported by the converter |
| Span error rate by endpoint | timeseries | 🟡 · ✖ bad_data: 1:2: parse error: unexpected identifier | Datadog span queries read indexed spans (its retention filters decide which); Dash0 counts the spans it stores, after its sampling rules, so counts can differ and a count threshold tuned on Datadog's indexed spans may need retuning |
| Checkout p95 (spans) | query_value | 🟡 · ✔ returns data | Datadog span queries read indexed spans (its retention filters decide which); Dash0 counts the spans it stores, after its sampling rules, so counts can differ and a count threshold tuned on Datadog's indexed spans may need retuning<br>span duration in nanoseconds, as Datadog shows @duration |

<details><summary>Query translations</summary>

- **Host CPU and load**  
  Datadog: `avg:system.cpu.user{$env} by {host}`  
  Dash0: `100 * avg by (host_name) ({otel_metric_name="system.cpu.utilization", cpu_mode="user", $env})`
- **Host CPU and load**  
  Datadog: `avg:system.load.1{$env}`  
  Dash0: `avg ({otel_metric_name="system.cpu.load_average.1m", $env})`
- **Order conversion %**  
  Datadog: `100 * a / b  where a = sum:checkout.orders.count{$env}.as_count(); b = sum:checkout.requests.count{$env}.as_count()`  
  Dash0: `((100) * (sum (increase({otel_metric_name="checkout.orders.count", $env}[$__interval])))) / (sum (increase({otel_metric_name="checkout.requests.count", $env}[$__interval])))`
- **Top endpoints by hits**  
  Datadog: `top(q, 10, 'mean', 'desc')  where q = sum:trace.http.server.request.hits{service:checkout,$env} by {resource_name}.as_count()`  
  Dash0: `topk(10, sum by (dash0_operation_name) (histogram_count(increase({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", service_name="checkout", $env}[$__interval]))))`
- **p95 latency by service**  
  Datadog: `lat  where lat = p95:trace.http.server.request{$service,env:prod} by {service}`  
  Dash0: `histogram_quantile(0.95, sum by (service_name) (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", $service, deployment_environment_name="prod"}[$__interval])))`
- **p95 latency by service**  
  Datadog: `week_before(lat_lw)  where lat = p95:trace.http.server.request{$service,env:prod} by {service}; lat_lw = p95:trace.http.server.request{$service,env:prod} by {service}`  
  Dash0: `histogram_quantile(0.95, sum by (service_name) (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", $service, deployment_environment_name="prod"}[$__interval] offset 1w)))`
- **Request duration**  
  Datadog: `d  where d = avg:checkout.request.duration{$env}`  
  Dash0: `histogram_avg(sum (rate({otel_metric_name="checkout.request.duration", $env}[$__interval])))`
- **Error logs by service**  
  Datadog: `logs: status:error env:$env.value -"health check"`  
  Dash0: `sum by (service_name) (increase({otel_metric_name="dash0.logs", otel_log_severity_range=~"ERROR|FATAL", otel_log_body!~"(?i).*health check.*", $env}[$__interval]))`
- **Checkout errors**  
  Datadog: `logs: service:checkout (status:error OR status:warn) @http.status_code:5* "timeout"`  
  Dash0: `LogTable filters: [{'key': 'service.name', 'operator': 'is', 'value': 'checkout'}, {'key': 'otel.log.severity.range', 'operator': 'is_one_of', 'values': ['ERROR', 'FATAL', 'WARN']}, {'key': 'http.status_code', 'operator': 'starts_with', 'value': '5'}, {'key': 'otel.log.body', 'operator': 'contains', 'value': 'timeout'}]`
- **Span error rate by endpoint**  
  Datadog: `100 * errors / hits  where errors = service:checkout status:error env:$env; hits = service:checkout env:$env`  
  Dash0: `((100) * (sum by (dash0_operation_name) (increase({otel_metric_name="dash0.spans", service_name="checkout", otel_span_status_code="ERROR", $env}[$__interval])))) / (sum by (dash0_operation_name) (increase({otel_metric_name="dash0.spans", service_name="checkout", $env}[$__interval])))`
- **Checkout p95 (spans)**  
  Datadog: `q  where q = service:checkout @http.status_code:2*`  
  Dash0: `1e9 * histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.duration", service_name="checkout", http_response_status_code=~"2.*"}[$__range])))`

</details>

### Edge Hosts (free layout)  →  `dashboards/edge-hosts-free-layout.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Usable memory % | timeseries | ✅ · ✔ returns data |  |
| Network in (bytes/s) | timeseries | ✅ · ✔ returns data |  |
| Error ratio | query_value | ✅ · ✖ bad_data: 1:2: parse error: unexpected identifier | read from `dash0.spans.red`, which Dash0 computes from every span it receives before its sampling rules, as Datadog computes `trace.*` metrics. If nothing samples your spans, `apm_unsampled: true` reads the stored spans (`dash0.spans`) instead |
| Queue depth change | change | 🟡 · ✖ bad_data: 1:2: parse error: unexpected identifier | change widget shown as a table of current values |
| Free Text | free_text | ✅  |  |
| Iframe | iframe | 🔴  | iframes are not supported in Dash0 dashboards |
| Image | image | 🔴  | images are not supported in Dash0 dashboards |

<details><summary>Query translations</summary>

- **Usable memory %**  
  Datadog: `avg:system.mem.pct_usable{kube_cluster_name:edge-1} by {host}`  
  Dash0: `avg by (host_name) (sum by (host_name) ({otel_metric_name="system.memory.usage", system_memory_state=~"free|cached|buffered", k8s_cluster_name=~"(?i)edge-1"}) / sum by (host_name) ({otel_metric_name="system.memory.usage", k8s_cluster_name=~"(?i)edge-1"}))`
- **Network in (bytes/s)**  
  Datadog: `sum:system.net.bytes_rcvd{kube_cluster_name:edge-1,!host:canary-*} by {host}`  
  Dash0: `sum by (host_name) (rate({otel_metric_name="system.network.io", system_network_direction="receive", k8s_cluster_name=~"(?i)edge-1", host_name!~"canary-.*"}[$__interval]))`
- **Error ratio**  
  Datadog: `e / h  where e = sum:trace.http.server.request.errors{env:prod} by {service}.as_count(); h = sum:trace.http.server.request.hits{env:prod}.as_count()`  
  Dash0: `(sum by (service_name) (histogram_count(increase({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", otel_span_status_code="ERROR", deployment_environment_name="prod"}[$__interval])))) / on() group_left() (sum (histogram_count(increase({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", deployment_environment_name="prod"}[$__interval]))))`
- **Queue depth change**  
  Datadog: `avg:checkout.queue.depth{env:prod} by {kube_namespace}.rollup(max, 60)`  
  Dash0: `avg by (k8s_namespace_name) (max_over_time({otel_metric_name="checkout.queue.depth", deployment_environment_name="prod"}[60s]))`

</details>
