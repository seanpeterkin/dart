# Sentry → Dash0 migration report

| | Total | ✅ Translated | 🟡 Approximated | 🔴 Needs review |
|---|---|---|---|---|
| Dashboards | 3 | | | |
| Widgets | 17 | 1 | 11 | 5 |
| Alerts | 15 | 0 | 7 | 8 |
| Synthetic tests | 5 | 0 | 4 | 1 |

Legend: ✅ same semantics · 🟡 works, small semantic difference noted · 🔴 placeholder created, a human should finish it

## Notification channels

| Channel | Dash0 channel type | Terraform key |
|---|---|---|
| `jane@example.com` | email_v2 | `email_jane_example_com` |
| `omar@example.com` | email_v2 | `email_omar_example_com` |
| `Opsgenie Platform (integration 4)` | opsgenie | `opsgenie_4_platform` |
| `PagerDuty Backend on-call (integration 2)` | pagerduty | `pagerduty_2_backend_on_call` |
| `Slack #backend-alerts (integration 1)` | slack | `slack_1_backend_alerts` |
| `Microsoft Teams web-oncall (integration 3)` | teams | `teams_3_web_oncall` |

Set the secrets in `terraform/terraform.tfvars` (see the `.example`).

## Alerts → check rules

### 🟡 API p95 latency
Sentry (metric_issue/static): `events_analytics_platform: p95(span.duration) | environment:prod over 15m`  
Dash0: `histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", service_name="backend", deployment_environment_name="prod"}[15m]))) > $__threshold`  
Channels: `PagerDuty Backend on-call (integration 2)`, `Slack #backend-alerts (integration 1)`
- assumed service.name = project slug `backend`
- threshold 1600 ms → 1.6 s
- threshold 250 ms → 0.25 s

### 🟡 Web failure rate
Sentry (metric_issue/static): `events_analytics_platform: failure_rate() over 5m`  
Dash0: `sum (increase({otel_metric_name="dash0.spans", service_name="web", otel_span_status_code="ERROR"}[5m])) / sum (increase({otel_metric_name="dash0.spans", service_name="web"}[5m])) > $__threshold`  
Channels: `jane@example.com`, `omar@example.com`, `Microsoft Teams web-oncall (integration 3)`
- Sentry failure = span status other than ok/cancelled/unknown; Dash0 error ratio = span status ERROR
- assumed service.name = project slug `web`
- resolve threshold 0.02 (lte) not carried over; Dash0 resolves when the threshold is no longer crossed
- workflow 41: notifies only at Sentry priority HIGH or higher; Dash0 notifies at every alert state
- workflow 41: email to team #backend expanded to its 2 current members; later membership changes are not followed (1 without an email left out)
- workflow 41: Sentry webhook (legacy plugin) actions do not export their URL; recreate it as a Dash0 webhook channel

### 🟡 Orders too quiet
Sentry (metric_issue/static): `events_analytics_platform: count() | environment:prod over 1h`  
Dash0: `((sum (increase({otel_metric_name="dash0.spans", service_name="backend", deployment_environment_name="prod"}[1h]))) or vector(0)) < $__threshold`  
Channels: `PagerDuty Backend on-call (integration 2)`, `Slack #backend-alerts (integration 1)`
- assumed service.name = project slug `backend`

### 🟡 Slow batch jobs
Sentry (metric_issue/static): `events_analytics_platform: avg(span.duration) | environment:prod over 4h`  
Dash0: `histogram_avg(sum (rate({otel_metric_name="dash0.spans.red", service_name="backend", deployment_environment_name="prod"}[4h]))) > $__threshold` 
- assumed service.name = project slug `backend`
- threshold 3000 ms → 3 s
- disabled in Sentry
- evaluation interval raised to 5m (Dash0 requires it for windows over 70m)
- workflow 42 is disabled in Sentry; no channel from it

### 🔴 Error anomaly
Sentry (metric_issue/dynamic): `events: count() | environment:prod over 15m`  
Dash0: `sum (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception", service_name="backend", deployment_environment_name="prod"}[15m]))` 
- Sentry error events counted as OTel exception span events; exceptions recorded outside a span, or SDK-only errors, are missed
- assumed service.name = project slug `backend`
- Sentry anomaly detection (sensitivity low, alerts above the expected range, seasonality auto) has no Dash0 equivalent; base query kept, no rule created
- no Sentry alert connected, so no notification channel

### 🟡 Errors up vs last hour
Sentry (metric_issue/percent): `events: count() over 10m`  
Dash0: `100 * (sum (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception", service_name="web"}[10m]))) / ((sum (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception", service_name="web"}[10m] offset 1h))) > 0) > $__threshold`  
Channels: `Opsgenie Platform (integration 4)`
- Sentry error events counted as OTel exception span events; exceptions recorded outside a span, or SDK-only errors, are missed
- assumed service.name = project slug `web`
- percent change against 1h earlier: like Sentry, the rule compares current / earlier × 100 with the threshold (140 = 40% higher, 60 = 40% lower) and skips windows whose earlier value is 0
- workflow 43: Slack: channel name not exported (only id C0SPIKE); no channel created
- workflow 43: Opsgenie Platform: priority `P1` not carried over (Dash0 sets it from the alert state)
- workflow 43: notifies at most every 60 minutes; Dash0 channels repeat every 10 minutes

### 🟡 Web error logs
Sentry (metric_issue/static): `events_analytics_platform: count() | severity:error environment:staging over 10m`  
Dash0: `sum (increase({otel_metric_name="dash0.logs", otel_log_severity_range="ERROR", service_name="web", deployment_environment_name="staging"}[10m])) > $__threshold` 
- Sentry log severity `error` (free text) mapped to Dash0 severity range ERROR
- assumed service.name = project slug `web`
- Sentry MEDIUM threshold 700 becomes the Dash0 critical threshold (no HIGH condition)
- no Sentry alert connected, so no notification channel

### 🔴 Users hitting errors
Sentry (metric_issue/static): `events: count_unique(user) over 1h`  
- Sentry error events counted as OTel exception span events; exceptions recorded outside a span, or SDK-only errors, are missed
- aggregate `count_unique(user)` not supported on Sentry errors
- query not translatable; no rule created
- workflow 404 not in export

### 🔴 Deleted project latency
Sentry (metric_issue/static): `events_analytics_platform: p50(span.duration) over 15m`  
- project 99 not in projects.json
- no Sentry alert connected, so no notification channel

### 🔴 nightly-billing
Sentry (cron): `crontab 0 2 * * *`  
- Dash0 has no heartbeat/cron check; recreate as a log/span absence alert or keep in Sentry
- no Sentry alert connected, so no notification channel

### 🔴 Error Monitor
Sentry (error)  
Would route to: `jane@example.com` (no Dash0 rule created)
- Sentry issue semantics (grouping, first-seen, regression) have no Dash0 equivalent
- workflow 40: notifies at most every 30 minutes; Dash0 channels repeat every 10 minutes
- workflow 40: limited to environment `prod`; the Dash0 channels are not
- workflow 40 also requires trigger first_seen_event; not carried over

### 🔴 Issue Stream
Sentry (issue_stream)  
- Sentry issue semantics (grouping, first-seen, regression) have no Dash0 equivalent
- no Sentry alert connected, so no notification channel

### 🔴 App size
Sentry (preprod_size_analysis)  
- Sentry detector type `preprod_size_analysis` has no Dash0 equivalent
- no Sentry alert connected, so no notification channel

### 🟡 Web request rate
Sentry (metric_issue/static): `events_analytics_platform: epm() | environment:staging over 1m`  
Dash0: `60 * sum (rate({otel_metric_name="dash0.spans", service_name="web", deployment_environment_name="staging"}[1m])) > $__threshold` 
- assumed service.name = project slug `web`
- Sentry LOW threshold 300 not carried over (Dash0 has two levels)
- resolve threshold 300 (lte) not carried over; Dash0 resolves when the threshold is no longer crossed
- no Sentry alert connected, so no notification channel

### 🔴 New issues in backend
Sentry (workflow)  
Would route to: `jane@example.com` (no Dash0 rule created)
- Sentry issue alert (trigger first_seen_event) has no Dash0 equivalent; recreate it by hand or keep it in Sentry
- connected to detector 22 of type `error`
- workflow 40: notifies at most every 30 minutes; Dash0 channels repeat every 10 minutes
- workflow 40: limited to environment `prod`; the Dash0 channels are not

## Synthetic tests → synthetic checks

| Test | Sentry type | Status | Dash0 schedule | Test run in Dash0 | Notes |
|---|---|---|---|---|---|
| Web health | uptime | 🟡 | every 1m from us-north-virginia |  | Sentry default 2xx success criterion made explicit (verify)<br>Sentry picks check regions itself and they are not in the export; runs from `us-north-virginia` only<br>Sentry waited for 3 consecutive failures; Dash0 alerts on the first failed run<br>Sentry environment `prod` not carried over (Dash0 synthetic checks have no environment)<br>no Sentry alert connected, so no notification channel |
| Orders API | uptime | 🟡 | every 5m from us-north-virginia |  | status code assertion that always passes dropped<br>Sentry picks check regions itself and they are not in the export; runs from `us-north-virginia` only<br>Sentry waited for 2 consecutive successes; Dash0 resolves on the first successful run<br>auto-detected by Sentry<br>no Sentry alert connected, so no notification channel |
| Admin API | uptime | 🟡 | every 10m from us-north-virginia |  | headers `Authorization`, `X-Api-Key` not exported; the check stays disabled until the values are set in the Terraform variable `synthetic_check_headers` (or in the YAML before `dash0 apply`)<br>Sentry picks check regions itself and they are not in the export; runs from `us-north-virginia` only<br>Sentry waited for 2 consecutive failures; Dash0 alerts on the first failed run<br>Sentry environment `prod` not carried over (Dash0 synthetic checks have no environment) |
| Legacy status page | uptime | 🔴 | every 2m from us-north-virginia |  | `or` assertion has no Dash0 equivalent (a check passes only if every assertion does); the check is created disabled<br>Sentry picks check regions itself and they are not in the export; runs from `us-north-virginia` only<br>no Sentry alert connected, so no notification channel |
| Staging health | uptime | 🟡 | every 30m from us-north-virginia |  | Sentry picks check regions itself and they are not in the export; runs from `us-north-virginia` only<br>Sentry environment `staging` not carried over (Dash0 synthetic checks have no environment)<br>disabled in Sentry<br>no Sentry alert connected, so no notification channel |

## Dashboards

### Backend overview  →  `dashboards/backend-overview.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Requests and p95 | spans/line | 🟡  | Sentry span.op `http.server` inferred from OTel span kind and attributes<br>assumed service.name = project slug `backend`; assumed service.name = project slug `web`<br>durations (seconds) and other values share one axis; no unit set |
| Latency by route | spans/line | 🟡  | Sentry transactions (segment spans) approximated as SERVER spans<br>`http.route` mapped to `http.route`, a label Dash0 documents on spans metrics<br>assumed service.name = project slug `backend`; assumed service.name = project slug `web`<br>Sentry charts only the top 3 groups (ranked over the whole range, the rest as Other); Dash0 shows every group |
| Errors by type | error-events/bar | 🟡  | Sentry error events counted as OTel exception span events; exceptions recorded outside a span, or SDK-only errors, are missed<br>Sentry `error.type` mapped to the span event attribute exception.type<br>assumed service.name = project slug `backend`; assumed service.name = project slug `web`<br>Sentry charts only the top 5 groups (ranked over the whole range, the rest as Other); Dash0 shows every group |
| p95 latency | spans/big_number | 🟡  | assumed service.name = project slug `backend`; assumed service.name = project slug `web` |
| Throughput | spans/area | 🟡  | assumed service.name = project slug `backend`; assumed service.name = project slug `web`<br>Sentry area chart shown as lines |
| Runbook | text | ✅  |  |
| Slow transactions | transaction-like/line | 🟡  | Sentry transactions (segment spans) approximated as SERVER spans<br>assumed service.name = project slug `backend`; assumed service.name = project slug `web` |

<details><summary>Query translations</summary>

- **Requests and p95**  
  Sentry: `count() | span.op:http.server`  
  Dash0: `sum (increase({otel_metric_name="dash0.spans", otel_span_kind="SERVER", http_request_method!="", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval]))`
- **Requests and p95**  
  Sentry: `p95(span.duration) | span.op:http.server`  
  Dash0: `histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", http_request_method!="", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval])))`
- **Latency by route**  
  Sentry: `p95(span.duration) | is_transaction:true by http.route`  
  Dash0: `histogram_quantile(0.95, sum by (http_route) (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval])))`
- **Errors by type**  
  Sentry: `count() by error.type`  
  Dash0: `sum by (exception_type) (increase({otel_metric_name="dash0.span.events", otel_span_event_name="exception", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval]))`
- **p95 latency**  
  Sentry: `p95(span.duration)`  
  Dash0: `histogram_quantile(0.95, sum (rate({otel_metric_name="dash0.spans.red", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__range])))`
- **Throughput**  
  Sentry: `epm()`  
  Dash0: `60 * sum (rate({otel_metric_name="dash0.spans", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval]))`
- **Slow transactions**  
  Sentry: `avg(transaction.duration)`  
  Dash0: `histogram_avg(sum (rate({otel_metric_name="dash0.spans.red", otel_span_kind="SERVER", service_name=~"^(?:backend|web)$", deployment_environment_name="prod"}[$__interval])))`

</details>

### Logs and leftovers  →  `dashboards/logs-and-leftovers.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Error logs | logs/table | 🟡  | Sentry log severity `error` (free text) mapped to Dash0 severity range ERROR<br>full-text search "timeout" kept as a body `contains` filter<br>Sentry `release` mapped to service.version (release `pkg@1.2.3` vs version; backfill unverified)<br>Sentry columns trace not carried over; Dash0 shows time, level, service and body |
| Routes by volume | spans/table | 🟡  | Sentry `release` mapped to service.version (release `pkg@1.2.3` vs version; backfill unverified)<br>`http.route` mapped to `http.route`, a label Dash0 documents on spans metrics<br>Sentry table shown as one row per series with its value over the range (Sentry's sort and row limit not carried over) |
| Top routes | spans/top_n | 🟡  | Sentry `release` mapped to service.version (release `pkg@1.2.3` vs version; backfill unverified)<br>`http.route` mapped to `http.route`, a label Dash0 documents on spans metrics<br>top-N per step, not over the range |
| Unresolved issues | issue/table | 🔴  | Sentry widget type `issue` has no Dash0 equivalent |
| Browsers | spans/wheel | 🔴  | Sentry display type `wheel` has no Dash0 panel |
| Unique users | spans/big_number | 🔴  | aggregate `count_unique(user)` not supported |
| Release crash-free | metrics/line | 🔴  | Sentry widget type `metrics` has no Dash0 equivalent |

<details><summary>Query translations</summary>

- **Error logs**  
  Sentry: `logs: (severity:error timeout) (release:["backend@1.4.0"])`  
  Dash0: `LogTable filters: [{'key': 'otel.log.severity.range', 'operator': 'is', 'value': 'ERROR'}, {'key': 'otel.log.body', 'operator': 'contains', 'value': 'timeout'}, {'key': 'service.version', 'operator': 'is', 'value': 'backend@1.4.0'}]`
- **Routes by volume**  
  Sentry: `count() | release:["backend@1.4.0"] by http.route`  
  Dash0: `sum by (http_route) (increase({otel_metric_name="dash0.spans", service_version="backend@1.4.0"}[$__range]))`
- **Routes by volume**  
  Sentry: `avg(span.duration) | release:["backend@1.4.0"] by http.route`  
  Dash0: `histogram_avg(sum by (http_route) (rate({otel_metric_name="dash0.spans.red", service_version="backend@1.4.0"}[$__range])))`
- **Top routes**  
  Sentry: `count() | release:["backend@1.4.0"] by http.route`  
  Dash0: `topk(3, sum by (http_route) (increase({otel_metric_name="dash0.spans", service_version="backend@1.4.0"}[$__interval])))`

</details>

### My services  →  `dashboards/my-services.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Log volume | logs/bar | 🟡  | Sentry "My Projects" filter depends on the viewer; no service filter applied<br>Sentry log severity `error,warning` (free text) mapped to Dash0 severity range ERROR,WARN |
| Failure rate | spans/big_number | 🟡  | Sentry "My Projects" filter depends on the viewer; no service filter applied<br>Sentry failure = span status other than ok/cancelled/unknown; Dash0 error ratio = span status ERROR |
| Legacy | spans/None | 🔴  | displayType missing from export |

<details><summary>Query translations</summary>

- **Log volume**  
  Sentry: `count() | severity:[error,warning]`  
  Dash0: `sum (increase({otel_metric_name="dash0.logs", otel_log_severity_range=~"^(?:ERROR|WARN)$", deployment_environment_name=~"^(?:prod|staging)$"}[$__interval]))`
- **Failure rate**  
  Sentry: `failure_rate()`  
  Dash0: `sum (increase({otel_metric_name="dash0.spans", deployment_environment_name=~"^(?:prod|staging)$", otel_span_status_code="ERROR"}[$__range])) / sum (increase({otel_metric_name="dash0.spans", deployment_environment_name=~"^(?:prod|staging)$"}[$__range]))`

</details>
