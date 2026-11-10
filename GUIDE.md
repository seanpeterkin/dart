# Expedite migration of assets to Dash0 using DART

DART (**D**ashboards, **A**lerts & **R**ules → **T**erraform) exports Datadog dashboards, monitors and HTTP synthetic tests, converts them to Dash0 dashboards, check rules and synthetic checks that query your OpenTelemetry data, and generates a Terraform module to manage them.

**Sentry (preview).** `dart export sentry` and `dart convert sentry` follow the same workflow; see [Sentry (preview)](#sentry-preview). Metric monitors become check rules, uptime monitors become synthetic checks and alert workflows become notification channels. The rest of this guide describes Datadog.

## The workflow

1. **Dual-ship telemetry.** Add a Dash0 exporter next to the Datadog exporter in your OpenTelemetry Collector so both platforms receive the same data.
2. **Export.** `dart export datadog` saves your Datadog dashboards, monitors, synthetic tests and metric metadata as JSON.
3. **Convert and validate.** `dart convert datadog --validate` writes Dash0 dashboards, check rules, synthetic checks, a Terraform module and a migration report, runs every translated query against Dash0, and test-runs each synthetic check once.
4. **Review.** Work through the report: fix what it flags, adjust the mapping file if names differ, and re-run convert.
5. **Apply.** `terraform apply` creates everything in Dash0. From here on, dashboards, alerts and synthetic checks change through pull requests.
6. **Cut over.** Route on-call to Dash0, retire the Datadog monitors and synthetic tests, and remove the Datadog exporter from the Collector.

Steps 2 to 4 are repeatable. Re-running them is safe and is the normal way to pick up changes people make in Datadog before cutover.

## Before you start

The tool assumes your telemetry is OpenTelemetry: services instrumented with OTel SDKs or auto-instrumentation, sent through an OTel Collector that uses the `datadog` exporter today. Translated queries select the original OTel metrics, spans and logs in Dash0, so this is what lets them return the same numbers.

**If some data comes from the Datadog Agent** (Agent integrations such as `postgresql.*` or `redis.*`, or DogStatsD custom metrics), plan to replace those sources with OTel receivers first. The tool still translates those queries, but validation will show them as empty until an OTel source exists, and you will usually add a mapping entry for each renamed metric.

**Tools**

| Tool | Version | Used for |
| --- | --- | --- |
| Python | 3.10 or later, with `requests` and `PyYAML` (`pip install -r requirements.txt`) | Running the CLI |
| Terraform | 1.5 or later | Applying the generated module |
| Dash0 CLI (optional) | Any recent | `dash0 apply` for teams not using Terraform |

**Credentials**

| Key | Where to create it | Permissions needed |
| --- | --- | --- |
| Datadog API key | Organization Settings, API Keys | Any API key |
| Datadog application key | Organization Settings, Application Keys | `dashboards_read`, `monitors_read`, `metrics_read`, `synthetics_read` |
| Or: a Datadog personal or service access token | Personal Settings (personal), or a service account (service) | The same scopes. Set it as `DD_ACCESS_TOKEN` instead of both keys; it is sent as a Bearer token |
| Dash0 auth token | Dash0 Settings, Auth Tokens | Query the target dataset; create and update dashboards, check rules, synthetic checks and notification channels |

The Datadog keys only need read access: the tool never changes anything in Datadog.

**Decide up front**

- Which Dash0 dataset the migrated assets go into (for example one per environment).
- Which dashboards and monitors are worth migrating. Exporting by team tag or title keeps the first run small and reviewable.

## Install and configure

Clone the repository, install the two dependencies, and put credentials in a `.env` file in the repository folder.

```bash
git clone https://github.com/seanpeterkin/dart.git
cd dart
pip3 install -r requirements.txt
```

Create `.env` from `.env.example` (the tool also reads these from the environment, which is the better option in CI):

```bash
DD_SITE=datadoghq.com          # datadoghq.eu, us3.datadoghq.com, us5.datadoghq.com, ap1.datadoghq.com ...
DD_API_KEY=...
DD_APP_KEY=...
# or, instead of both keys, a personal or service access token:
# DD_ACCESS_TOKEN=...
DASH0_API_URL=https://api.<region>.aws.dash0.com
DASH0_AUTH_TOKEN=auth_...
DASH0_DATASET=default
```

Run the tool with the wrapper script or as a Python module; both take the same arguments:

```bash
./dart.sh --help
python3 -m dart --help
```

Keep `.env` out of version control. The generated output, by contrast, is meant to be committed: it becomes the source of truth for your Dash0 dashboards and alerts. Convert writes a `.gitignore` into the output folder that keeps `terraform.tfvars`, Terraform state and `.terraform/` out of commits.

## Step 1: Export from Datadog

`export` saves a self-contained bundle: one JSON file per dashboard, all matching monitors, and the Datadog type (count, gauge, distribution) of every metric they reference. Its `export.json`, written last, names the source and the filters used; `convert` refuses a bundle from another source, and one whose export was interrupted (it has no `export.json`). An unchanged Datadog configuration exports byte-identical, so a bundle can be diffed between runs. The type decides how each query is translated, so always convert from a fresh export.

```bash
./dart.sh export datadog --out datadog-export \
  --dashboard-filter "payments" \
  --dashboard-filter "checkout" \
  --dashboard-id abc-123-xyz,def-456-uvw \
  --monitor-tags team:payments \
  --synthetic-tags team:payments
```

| Flag | Effect |
| --- | --- |
| `--dashboard-filter TEXT` | Dashboards whose title contains TEXT (case-insensitive). Repeat the flag for several filters. |
| `--dashboard-id ID` | Specific dashboards by id, the part of the Datadog URL after `/dashboard/` (for example `abc-123-xyz`). Repeat the flag or comma-separate. Unknown ids print a warning. |
| `--monitor-tags TAGS` | Only monitors carrying all of these tags, for example `team:payments` or `team:payments,env:prod`. Omit to export all. |
| `--synthetic-filter TEXT` | Synthetic tests whose name contains TEXT. Repeat the flag for several filters. |
| `--synthetic-tags TAGS` | Only synthetic tests carrying all of these tags. Omit both synthetic flags to export all tests. |
| `--no-dashboards`, `--no-monitors`, `--no-synthetics` | Skip that asset type, for example to migrate only synthetic tests. |
| `--out DIR` | Where the bundle goes (default `datadog-export`). |

Title filters and ids combine: a dashboard is exported when it matches any filter or any id. With neither flag, every dashboard is exported.

Datadog creates a monitor of type `synthetics alert` for every synthetic test. Convert skips those monitors because the synthetic test itself is migrated, alerting included.

Migrating one team at a time keeps each report small enough to review.

The bundle holds Datadog's raw definitions, secrets included: synthetic test headers, basic-auth passwords, and credentials in test URLs or bodies. Treat it like `.env`. Export writes a `.gitignore` into the bundle so Git skips it, and convert never copies those secrets into its output. To convert on another machine, move the bundle there the way you would move any secret.

## Step 2: Convert and validate

`convert` turns the bundle into Dash0 assets. With `--validate`, it also sends every translated query to the Dash0 query API and records whether it parsed and returned data.

**Already migrated with an earlier version?** It wrote to `dash0/`, and your Terraform state is in `dash0/terraform`. Add `--out dash0` to every convert, migrate and compare; the new default, `dash0/datadog/`, would start an empty module and `terraform apply` would create every asset a second time.

```bash
./dart.sh convert datadog --bundle datadog-export --dataset production --validate
```

It writes to `dash0/datadog/` (change it with `--out DIR`):

```text
dash0/datadog/
├── dashboards/*.yaml          Perses dashboards, one per Datadog dashboard
├── check-rules/*.yaml         one PrometheusRule per Datadog monitor
├── synthetic-checks/*.yaml    one Dash0SyntheticCheck per Datadog HTTP test
├── terraform/                 Terraform module that manages all of them
├── migration-report.md        what was translated, approximated, skipped or flagged
└── migration-report.json      the same, for scripts
```

Dashboards land in a `/Migrated from Datadog` folder in Dash0. Each check rule carries the Datadog monitor id and tags as labels, so you can always trace a rule back to its source.

**One folder per source.** Every source has its own output folder, `dash0/<source>/`, and its own Terraform module. Re-running convert for the same source replaces that source's YAML. Convert refuses, and changes nothing, when `--out` points at a folder that holds another source's output, because the next `terraform apply` there would destroy the other source's assets in Dash0. It also refuses a folder with converted YAML or Terraform files but no `migration-report.json`, or with a report that does not name its source (output of the older `dd2dash0`), since it cannot tell which source wrote them.

To export, convert and validate in a single run, use `migrate`, which accepts the flags of both steps. It writes the bundle to `--bundle` (default `datadog-export`) and the output to `--out` (default `dash0/datadog/`). Because the bundle holds secrets, migrate refuses a `--bundle` inside `--out`:

```bash
./dart.sh migrate datadog --monitor-tags team:payments --validate
```

Run validation after the Dash0 exporter has been sending data for at least an hour. Queries over metrics that have no data yet show as empty, which is easy to confuse with a naming problem.

For synthetic tests, `--validate` sends each converted check to Dash0's test endpoint, which runs it once from one location without creating it. The report shows the location, HTTP status, duration and any failed assertion. Checks whose password or credential headers are not in the YAML, and checks that ran only from private locations, are not test-run; the report says why.

## Step 3: Review the migration report

Open `dash0/datadog/migration-report.md`. It opens with totals, then lists every monitor and every widget with its original Datadog query, the PromQL it became, a status, and the validation result.

| Status | Meaning | What to do |
| --- | --- | --- |
| Translated | Same semantics as in Datadog | Spot-check a few, nothing else |
| Approximated | Works, with a small difference the note describes (for example a dropped smoothing function). Monitors get a check rule created **disabled**, so an approximation never pages before someone has checked it | Read the note, accept it or edit the YAML, then enable the rule |
| Needs review | No safe automatic equivalent. Dashboards get a Markdown placeholder panel explaining why; monitors get a check rule created **disabled** | Rebuild by hand, then enable |

| Validation result | Meaning | What to do |
| --- | --- | --- |
| Returns data | Dash0 accepted the query and found series | Nothing |
| No data yet | Valid PromQL, no matching series | Expected for week-over-week comparisons, new metrics or rare events; otherwise check names with the mapping file |
| Rejected | Dash0 returned a parse or evaluation error | Fix the YAML or the mapping and re-run convert |

Work through it in this order:

1. Fix naming problems in the mapping file first, because one entry can fix many queries at once. Re-run convert.
2. Fix the remaining items directly in the YAML files under `dashboards/` and `check-rules/`.
3. Commit the output to a repository so the review happens in a pull request.

Editing the YAML by hand is normal and expected. Once you edit a file, stop re-running convert over that output directory, or point convert at a fresh directory and diff the two.

## Step 4: Apply with Terraform

The generated module uses the official `dash0hq/dash0` provider and reads the YAML files with `file()`, so engineers review dashboards and alerts as YAML and the HCL stays a thin index.

| File | Contents |
| --- | --- |
| `versions.tf` | Terraform and provider version pins (`dash0hq/dash0 ~> 1.6`) |
| `provider.tf` | Provider block; credentials come from `DASH0_API_URL` and `DASH0_AUTH_TOKEN` |
| `variables.tf` | `dataset` and the sensitive `notification_secrets`, `synthetic_check_passwords` and `synthetic_check_headers` maps |
| `dashboards.tf` | One `dash0_dashboard` per YAML file, via `for_each` |
| `check_rules.tf` | One `dash0_check_rule` per YAML file, with notification channel ids merged in |
| `synthetic_checks.tf` | One `dash0_synthetic_check` per YAML file, with notification channel ids merged into `spec.notifications.channels` |
| `notification_channels.tf` | Channels recovered from monitor and synthetic test messages |
| `outputs.tf` | Links to every dashboard, rule and synthetic check created |

```bash
cd dash0/datadog/terraform
export DASH0_API_URL=https://api.<region>.aws.dash0.com
export DASH0_AUTH_TOKEN=auth_...
terraform init
terraform plan
terraform apply
```

**Notification channels.** The tool reads `@slack-…`, `@pagerduty-…`, `@opsgenie-…`, `@webhook-…`, `@teams-…` and e-mail handles from monitor messages and creates one Dash0 channel per handle. E-mail channels are created right away. The others need a secret (Slack webhook URL, PagerDuty integration key, Opsgenie API key, webhook URL), so they are only created once you add it. Copy `terraform.tfvars.example` to `terraform.tfvars` and fill it in, or pass the map through `TF_VAR_notification_secrets` from your secret store. Until then, `plan` and `apply` work and the rules simply have no routing.

**Synthetic check credentials.** Basic-auth passwords and credential headers (`Authorization`, `Cookie`, headers whose name contains `key`, `token`, `secret`, `auth`, `password`, `signature` or `session`, and headers whose value is a `Bearer`, `Token`, `Basic` or `Digest` credential or a JWT) are blank in the YAML. Set them in `synthetic_check_passwords` (keyed by check) and `synthetic_check_headers` (keyed by check, then header name), in `terraform.tfvars` or through `TF_VAR_…`. Each such check stays disabled until all of its credentials are set. A test with a credential in its URL (user and password, a credential query or fragment parameter, or a JWT) or body (a credential field, a JWT, or a value that is a `Bearer`, `Token`, `Basic` or `Digest` credential) is not converted: recreate it by hand.

**State and CI.** Before the first real apply, add a remote backend (S3, GCS, Terraform Cloud) so the team shares state, and run `plan` on pull requests and `apply` on merge. After that, change dashboards and alerts through the repository, not the Dash0 UI, or the next apply will revert the UI edits.

**Not using Terraform?** The same YAML works with the Dash0 CLI: `dash0 apply -f dash0/datadog/dashboards/`, `dash0 apply -f dash0/datadog/check-rules/` and `dash0 apply -f dash0/datadog/synthetic-checks/`.

## Optional: spot-check alerts with compare

`compare` checks that a migrated alert sees the same numbers as the Datadog monitor it replaces. `--validate` proves a query runs; `compare` proves it returns the right values.

```bash
./dart.sh compare datadog
```

For each translated monitor it evaluates the Datadog monitor query in Datadog and the check rule expression in Dash0 over the same window, ending a minute before the last complete minute (Datadog is still ingesting its newest minute), then prints both values per group with the difference:

```text
Payment failures spiking
  adyen      datadog=   20  dash0=   21  Δ 5%
  stripe     datadog=    0  dash0=    0  Δ 0%
```

- Matching values mean the Dash0 rule will cross its threshold when the Datadog monitor does.
- A group on one side only, or a large gap, usually points to a tag or attribute name mismatch: fix it with a mapping entry and re-run convert.
- Small counts can differ by one or two because PromQL extrapolates counter increases.
- It is a snapshot of current values, so results are most telling while there is real traffic or errors to measure.
- Metric, log and `trace-analytics` monitors are checked; change, anomaly and needs-review monitors are skipped.

For synthetic tests, `compare` prints Datadog's latest result per location next to a fresh Dash0 test run of the converted check:

```text
Order API POST echo
  datadog  aws:ap-southeast-2     passed      239 ms
  datadog  aws:us-east-1          passed       90 ms
  dash0    us-north-virginia      passed       35 ms   HTTP 200, 4/4 assertions
```

Pass the mapping file you converted with (`--mapping`), so value mappings line up the groups. It needs both platforms receiving the same data, the Dash0 token, and a Datadog application key or access token with the `timeseries_query` scope (plus `logs_read_data` to check log monitors and `synthetics_read` for synthetic tests).

## Customizing mappings

**What gets mapped.** Your Datadog queries use Datadog names, but Dash0 stores your data under its original OpenTelemetry names. The Datadog exporter in your Collector renames some of the data on its way to Datadog: resource attributes become short tags, host metrics get Datadog Agent metric names, and spans become `trace.*` metrics. To build a working Dash0 query, the tool translates each Datadog name back to the original OTel name. That lookup table is the mapping.

Some examples of what the default mapping does:

| In the Datadog query | Original OTel name | In the Dash0 query |
| --- | --- | --- |
| Tag `service:checkout` | Resource attribute `service.name` | `service_name="checkout"` |
| Tag `env:prod` | Resource attribute `deployment.environment.name` | `deployment_environment_name="prod"` |
| Tag `payment.provider:adyen` | Attribute `payment.provider` (unchanged) | `payment_provider=~"(?i)adyen"` |
| Metric `system.cpu.user` | `system.cpu.utilization` where `cpu.mode` is `user`, as a fraction | `100 * {otel_metric_name="system.cpu.utilization", cpu_mode="user"}` |
| Metric `trace.http.server.request.hits` | Server spans | `{otel_metric_name="dash0.spans", otel_span_kind="SERVER"}` |
| Log search `status:error` | Log severity | `otel_log_severity_range="ERROR"` (the Datadog exporter delivers OTel FATAL logs as `emergency`, which maps to `FATAL`) |

Dots in attribute names become underscores in Dash0 query labels (`service.name` is queried as `service_name`).

**When you need to change it.** Usually you don't: the defaults match the standard Datadog exporter. You need a mapping file when your telemetry is named differently from what the defaults assume, for example:

- Your services set `deployment.environment` instead of `deployment.environment.name`, so the `env` tag has to point at a different attribute.
- A Datadog tag comes from a custom resource attribute, such as `team` from `team.name`.
- A dashboard uses a Datadog Agent metric the defaults don't cover.

The sign is in the migration report: a group of queries shows "no data yet" even though the data is visible in Dash0.

**How to fix a mismatch.**

1. Find a query marked "no data yet" in the report and note the tag or metric it filters on.
2. Look up the real name in Dash0: open the metric, a span or a log record in the Dash0 explorer and read its attribute names, or run a query such as `count by (otel_metric_name) ({otel_metric_name=~"system.*"})`.
3. Add one entry to a mapping file that says "this Datadog name means that OTel name".
4. Re-run convert with the file. One entry fixes every query that uses the name.

```yaml
# mapping.yaml: only list what differs from the defaults
tags:
  # Datadog tag: OTel attribute it comes from
  env: deployment.environment
  team: team.name

host_metrics:
  # Datadog metric name: the OTel metric to query instead
  system.io.util:
    otel: system.disk.io_time
    kind: counter
    scale: 100

apm_operations:
  # trace.<operation> name: span kind it represents
  rack.request: SERVER
  # or a kind plus filters that select only that operation's spans
  rpc.handle:
    kind: SERVER
    filters: {rpc_system: grpc}
```

A name can also map its values. Here Datadog's `env:production` becomes the cluster the data really carries, for metrics and for log searches, and one metric reads `cluster_name` from a different attribute than every other metric:

```yaml
tags:
  env:
    attribute: k8s.cluster.name
    values: {production: as-ue2-prod, staging: as-ue2-stg}
log_fields:
  env:
    attribute: k8s.cluster.name
    values: {production: as-ue2-prod, staging: as-ue2-stg}
metric_tags:
  aws.kafka.bytes_in_per_sec:
    cluster_name: aws.msk.cluster.name
```

```bash
./dart.sh convert datadog --bundle datadog-export --mapping mapping.yaml --validate
```

**Mapping file reference**

| Section | Maps a Datadog... | To an OTel... | Default examples |
| --- | --- | --- | --- |
| `tags` | tag (and optionally its values) | attribute (and values) | `service` to `service.name`, `env` to `deployment.environment.name`, `host` to `host.name`, `version` to `service.version`, `kube_namespace` to `k8s.namespace.name` |
| `metric_tags` | tag, on one metric only | attribute (and values) | None; overrides `tags` for that metric |
| `apm_tags` | tag on `trace.*` metrics | span attribute | `resource_name` to `dash0.operation.name`, `http.status_code` to `http.response.status_code` |
| `apm_operations` | `trace.<operation>` name | span kind, plus optional `filters` | `http.server.request` to SERVER, `http.client.request` to CLIENT. An operation not listed counts every span of the service, and the report says so |
| `apm_unsampled` | (true or false) | whether anything samples spans before Dash0 stores them | Server operations always read `dash0.spans.red`. `false` (default): other `trace.*` translations (client operations, attributes `dash0.spans.red` lacks) read sampled span metrics and are marked approximated. `true`: nothing samples spans (SDK, Collector or Dash0 sampling rules), so those translations are exact (see APM metrics under Known differences) |
| `host_metrics` | Agent-style host metric | hostmetrics metric, filter and scale | `system.cpu.user` to `system.cpu.utilization` with `cpu.mode=user`, times 100 |
| `log_fields` | log search facet (and optionally its values) | log record field (and values) | `service` to `service.name`, `host` to `host.name` |
| `log_status` | log `status:` value | severity range | `error` to ERROR or FATAL, `warn` to WARN |
| `case_sensitive_labels` | (list) | labels compared exactly | Resource identity labels; all other tag values match case-insensitively because Datadog lowercases them |

A `host_metrics` entry takes `otel` (the metric to query), and optionally `filters` (extra label matchers; a value starting with `~` is a regex, matched against the whole value), `scale` (a multiplier, for example 100 to turn a fraction into a percentage), `divide` (a divisor, for example 1048576 for a metric Datadog has in MiB) and `kind: counter` for cumulative counters. Memory, swap and disk byte metrics are divided by the unit Datadog's metric metadata names (`metric-units.json` in the export): bytes from the Datadog exporter, MiB or KiB from the Datadog Agent. Without that metadata DART assumes bytes and marks the rule approximated. For anything more complex, `expr` takes a full PromQL template where `{agg}`, `{by}` and `{filters}` are filled in from the original query; DART anchors any `=~` or `!~` regex in it to whole values. `mapping.example.yaml` in the repository has a starting point.

## What translates

Metric, APM and log queries translate directly. Datadog-only features are flagged for review.

| Datadog | Dash0 | Status |
| --- | --- | --- |
| OTel metric sent through the exporter (`orders.placed`) | `{otel_metric_name="orders.placed"}` | Translated |
| Count metrics with `.as_count()` / `.as_rate()` | `increase(...)` / `rate(...)` | Translated |
| Distributions (OTel histograms): `p95:` `avg:` `count:` `sum:` | `histogram_quantile` / `histogram_avg` / `histogram_count` / `histogram_sum` | Translated |
| Tags `service`, `env`, `host`, `version` and other tags | OTel attributes as labels (`service_name`, `payment_provider` …) | Translated |
| `otel.`-prefixed metrics | The original OTel metric | Translated |
| Agent-style host metrics (`system.cpu.user`, `system.load.1`, `system.mem.usable`, `system.net.bytes_rcvd` …) | OTel hostmetrics, in the unit Datadog's metadata names | Translated |
| Gauges in dashboards | The average of each chart interval (`avg_over_time(...[$__interval])`), Datadog's default rollup; `.rollup(max)` without an interval uses its method per interval | Translated |
| APM `trace.<op>.hits` / `.errors` / latency of server operations | `dash0.spans.red`, Dash0's RED metric (its service views read it too), which Dash0 computes from every span before its sampling rules, as Datadog computes `trace.*` metrics | Translated |
| APM `trace.*` of client or unmapped operations, or filtered / grouped by other attributes | `dash0.spans` counts and `dash0.spans.duration` latency (sampled) | Approximated |
| Log searches (`service:x status:error @attr:v "text"`), including whole-number comparisons and ranges (`@http.status_code:>=500`, `[500 TO 599]`) | `dash0.logs` counts, or LogTable filters; a numeric range becomes a regex over the value's digits | Translated |
| Span searches in dashboards (`spans` data source) and `trace-analytics` monitors: count, and avg / sum / median / pcNN of `@duration`, with `service`, `env`, `resource_name`, `status`, `span.kind`, `operation_name` and `@attribute` filters | `dash0.spans` counts and `dash0.spans.duration` latency (monitors keep Datadog's nanosecond thresholds) | Approximated (Datadog reads indexed spans) |
| Template variables (`$env`) | Dash0 filter variables. A name with `-` or `.` (`Device-ID`, `device.ip`) gets an identifier name (`Device_ID`) and every reference is renamed to match; the dashboard still shows the original name | Translated |
| Formulas and comparisons, `top()`, `week_before()`, `timeshift()`, `per_second()`, `per_minute()`, `abs()`, `default_zero()`, `count_nonzero()` … | PromQL arithmetic, `topk` / `bottomk`, `offset`, `rate`, `or vector(0)`, `count` … | Translated |
| Metric, query, log and `pct_change` / `change` monitors with warning and critical thresholds | Check rules with degraded and failed thresholds | Translated |
| Monitor formulas and functions (`max(last_1h): a / b`, `clamp_min(...)`) | The formula per minute (or per `.rollup()` interval), then the time aggregation over the window, as Datadog evaluates them: `max_over_time((a / b)[1h:1m])`. `sum` or `avg` over `.as_count()` queries aggregates each query first, Datadog's documented exception | Translated |
| `@slack-`, `@pagerduty-`, `@opsgenie-`, `@webhook-`, `@teams-`, e-mail handles | Dash0 notification channels | Translated |
| Timeseries, query value, toplist, table, pie / sunburst, note, group, log stream and log list stream widgets | TimeSeriesChart, StatChart, TimeSeriesTable, PieChart, Markdown, grid sections, LogTable | Translated |
| Formulas over log queries (`100 * errors / total`), log `cardinality` of a facet, log counts grouped by `status` | PromQL arithmetic over `dash0.logs` counts; `count(sum by (facet) (...) > 0)`; grouped by the log severity | Translated |
| `cumsum()`, `diff()`, smoothing functions, heatmap / distribution / change widgets, ratio formulas in single-value widgets, `min:` / `max:` on distributions | Closest PromQL equivalent | Approximated |
| `anomalies()`, `forecast()`, `outliers()` | Base query translated, rule created disabled | Needs review |
| `cumsum()` or division by a literal 0 in a monitor | Not converted (the alert would fire on a different condition) | Needs review |
| Recovery thresholds (`critical_recovery`, `warning_recovery`) | Not carried over: the check rule recovers once the value is back past its threshold | Approximated |
| A query that uses `$name` the dashboard does not define | The filter is removed and the report says so | Approximated |
| A synthetics alert monitor whose test is not in the export | Listed for review (normally the test replaces it) | Needs review |
| Composite, service check, SLO, event, process and RUM monitors | Not converted; the report suggests the Dash0 equivalent | Needs review |
| Host map, SLO, service summary, event stream, iframe and image widgets | Markdown placeholder panel | Needs review |
| Log aggregations over a measure (anything other than count and cardinality) | Not converted | Needs review |
| Log comparisons with decimal or negative bounds (`@duration:>1.5`) | Not converted (a log attribute is compared as text) | Needs review |
| Span searches with full text, numeric ranges, an OR across fields, or an aggregation other than count and duration | Not converted | Needs review |
| Log stream widgets whose search a LogTable filter cannot express (full-text search with a wildcard, or several full-text terms joined by OR) | Markdown placeholder panel | Needs review |

Monitor options without a check-rule equivalent (`notify_no_data`, `evaluation_delay`, `renotify_interval` and similar) are listed per monitor in the report so you can decide how to handle them.

## Synthetic tests

Datadog API tests of subtype `http` become Dash0 synthetic checks. Browser tests are skipped, because Dash0 synthetic checks do not support browser tests yet. Other API subtypes (SSL, TCP, DNS, ICMP, gRPC, WebSocket, UDP and multi-step) are listed in the report for manual follow-up.

| Datadog | Dash0 |
| --- | --- |
| Request method, URL, headers, body (`application/json`, form, GraphQL, text) | `request` with the same method, URL, headers and body kind |
| Basic authentication | `basicAuthentication`; the password comes from `synthetic_check_passwords` |
| `follow_redirects`, `accept_self_signed` | `redirects: follow` or `disabled`, `tls.allowInsecure` |
| `statusCode` assertion | `status_code` |
| `responseTime lessThan N` | `timing` (total) `lte N-1 ms`; Dash0 timing assertions accept only `lte` and `gte` |
| `header` assertion | `response_header` |
| `body contains`, `doesNotContain`, `is`, `matches` | `text_body` with the same operator |
| `body validatesJSONPath` | `json_body` with the same path, operator and value |
| `tick_every` | `schedule.interval` |
| `retry.count`, `retry.interval` | `retries` of kind `fixed` |
| Locations | Nearest Dash0 public location (see below) |
| `@slack-`, `@pagerduty-`, e-mail and other handles in the message | Notification channels attached to the check |
| Tags | Labels on the check |
| Test paused | Check created with `enabled: false` |

Dash0 runs synthetic checks from Brussels, London, Frankfurt, Oregon, North Virginia and Melbourne. Datadog locations map to the same metro where one exists (for example `aws:us-east-1` to `us-north-virginia`, `aws:eu-central-1` to `de-frankfurt`) and otherwise to the nearest region; the report notes every approximation. Private locations are not mapped.

These are flagged for review, and the check is created disabled: Datadog global variables such as `{{ API_HOST }}` in the URL or body; XPath, JSON schema and other assertions without a Dash0 equivalent; and tests that run only from private locations (the check gets a placeholder public location). A test that runs from both private and public locations keeps the public ones, is marked approximated, and stays enabled.

## Known differences

Expect these differences between the two platforms:

| Area | What you will see | Why |
| --- | --- | --- |
| Counter values | Small counts can differ by one or two | PromQL `increase()` extrapolates to the edges of the window; Datadog sums exact counts |
| Tag value case | Filters use case-insensitive regexes such as `sku=~"(?i)^(?:sku-003)$"` | Datadog lowercases tag values; OTel keeps the original case |
| Regex filters | Every regex filter is written as `^(?:...)$`, for example `host_name=~"^(?:web-.*)$"` for `host:web-*` | Dash0 matches `=~` and `!~` against any part of a value (`service_name=~"check"` also matches `checkout`), so DART anchors each regex to match whole values, as Datadog's filters do |
| Log counts | Dash0 can show an extra ungrouped series, and higher error counts, error rates and distinct counts | If the dataset turns span exception events into logs, those appear in `dash0.logs` with the body `exception`; Datadog never receives them as logs. Without them the counts match (checked live: 116 of 936 error logs on both). Add `otel_log_body!="exception"` to a migrated query to compare like for like |
| Host metric labels | Labels such as `cpu_mode` and `system_memory_state` | Dash0 stores hostmetrics with current semantic-convention names; the mapping handles this |
| Agent-only metrics | Some Datadog metrics have no OTel source | Metrics only the Datadog Agent produces need an OTel receiver or a mapping entry |
| Span search counts | Counts from `spans` queries and `trace-analytics` monitors can differ, so a count threshold may need retuning | Datadog reads the spans it ingested and indexed (its default retention filters keep every error span and a sample of the rest, so error counts can match while totals do not); Dash0 counts the spans it stored, after its sampling rules |
| APM metrics | `trace.*` of server operations can read up to about 10% below Datadog's; client operations and other attributes can read lower when spans are sampled | Server operations come from `dash0.spans.red`, the RED metric Dash0's service views also read, counted before Dash0's sampling rules. Dash0 leaves some spans out of it by design, so it can sit below Datadog's `trace.*` hits. `dash0.spans.red` holds server operations with a fixed set of labels only, so anything else reads sampled spans (exact when nothing samples them: `apm_unsampled: true`). Spans dropped before they reach Dash0 (SDK or Collector sampling) are missing from both |
| Up-down counters with delta temporality | Queries over them are rejected ("does not support ... Sum, temporality Delta and monotonicity false"); `--validate` says so next to the query | Dash0 accepts these at ingest but cannot query them. SDK temporality presets keep up-down counters cumulative, so they usually come from a receiver or a custom exporter: convert them with the Collector's `deltatocumulative` processor |
| Check rule names | Rules appear as `datadog - <monitor name>` | Dash0 shows PrometheusRule check rules as group name and alert name |
| Long windows | Rules over more than 70 minutes evaluate every 5 minutes | A Dash0 requirement; the tool sets it automatically |
| Percentiles | Datadog p95 can be missing while Dash0 has it | Datadog only computes percentiles on a distribution after they are enabled on that metric |
| Percentile values | p95 / p99 can differ by up to one histogram bucket width (for example 0.25 s in Datadog vs 0.36 s in Dash0) | Both estimate from the same OTel buckets: Datadog's sketch conversion lands on bucket edges, PromQL interpolates inside the bucket. Finer bucket boundaries shrink the gap |
| Synthetic locations | Some checks run from a different city, for example Sydney becomes Melbourne | Dash0 has six public locations; the tool picks the nearest one |
| Synthetic alert text | Datadog message text is not carried over | Dash0 writes its own alert text for synthetic checks; only the notification channels move |
| Location failure threshold | Datadog's "alert when N locations fail" setting has no direct equivalent | Dash0 evaluates each location; the report notes tests that used N greater than 1 |

## Sentry (preview)

`dart export sentry`, `convert sentry` and `migrate sentry` work like the Datadog commands (default bundle `sentry-export`, default output `dash0/sentry`), and the report uses the same statuses. `compare sentry` is not available.

| Sentry | Dash0 | Status |
| --- | --- | --- |
| Metric monitor, static threshold | Check rule (HIGH is critical, MEDIUM is degraded; LOW is not carried over) | Approximated when scoped to a project (see Project map); needs review when the query has no Dash0 equivalent |
| Metric monitor, percent change | Check rule | Approximated, same as above |
| Uptime monitor | Synthetic check | Always approximated: runs from one location (`us-north-virginia`), because Sentry does not export its regions |
| Alert workflow actions | Notification channels | See below |
| Dashboard | Dash0 dashboard, one panel per widget | Per widget: translated for line, bar and big number charts and text; approximated for area (shown as lines), grouped charts (Sentry shows only the top N groups), tables, a "My Projects" filter (no service filter applied) and mixed units; needs review for any other widget, and for every query widget when a project, environment, release or global filter cannot be applied |
| Anomaly (dynamic) monitors, cron monitors, error and issue-stream monitors, issue alerts, other monitor types | Listed in the report, nothing created | Needs review |

**Dashboards.** The dashboard's project, environment, release and global filters are added to every widget query. Widgets that cannot convert become a Markdown placeholder panel listing why and are never dropped: unsupported display or widget types, event lists other than logs, untranslatable queries, and prebuilt dashboards (Sentry does not export their widgets). The layout is scaled from Sentry's 6-column grid to Dash0's 24 columns.

Anomaly monitors keep their base query in the report without a rule. Dash0 has no cron or issue concept.

**Uptime checks.** The assertion tree becomes the check's assertions; with no assertion, an explicit 2xx check is written and noted. An `or`, a `not` or an assertion Dash0 cannot express makes the check Needs review and **disabled**. Credential headers work as for Datadog (see Synthetic check credentials): values are blank in the YAML, Terraform injects them from `synthetic_check_headers`, and the check is enabled once they are set. A credential in the URL or body means no check is written; recreate it by hand.

**Notification channels.** Actions of enabled workflows become channels: Slack, PagerDuty, Opsgenie and Microsoft Teams (all through a Sentry integration, whose id is part of the channel id), and email to users and teams, looked up in the exported members and teams (a team is expanded to its current members). A workflow that only links metric, uptime or cron monitors and has no trigger conditions gets no entry of its own: its channels attach to those monitors. Any other workflow (issue alerts) stays a Needs review entry. Actions Dash0 cannot route, such as webhooks, ticketing, issue owners, Slack direct messages or a Slack channel known only by id, are listed in the report; the monitor or check still gets its other channels and is approximated. A notification frequency other than every 10 minutes, a priority filter or an environment limit also makes the entry approximated.

**Credentials.** `SENTRY_AUTH_TOKEN` and `SENTRY_ORG` (the organization slug); `SENTRY_BASE_URL` only for a regional org, for example `https://de.sentry.io` (sentry.io SaaS only). The token needs `org:read`, `alerts:read` and `project:read`. Add `member:read` and `team:read` to resolve email recipients; without them export warns, skips `members.json` and `teams.json`, and email actions are reported as unresolved.

**Project map.** Without `--project-map FILE`, each Sentry project is assumed to send `service.name` equal to its slug, and the report says so. To override, convert takes a YAML file with one key:

```yaml
projects:
  backend: orders-api   # Sentry project slug: service.name
```

Slugs that are not in the export are reported as unused. A monitor on a wildcard project is Needs review when a map is given.

Export flags: `--project SLUG` (repeatable) limits monitors and alerts to those projects, `--no-detectors` skips monitors and alerts, and `--dashboard-filter`, `--dashboard-id` and `--no-dashboards` work as for Datadog.

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `export` fails with 403 | Application key missing a scope | Add the scopes listed under Before you start |
| `export` fails with 404 or connection errors | Wrong `DD_SITE` | Use the site from your Datadog URL, for example `datadoghq.eu` or `us5.datadoghq.com` |
| `export` stops at "HTTP 403 for the metadata of metric" | The application key lacks `metrics_read` | Add the scope. The export stops because metric types decide how counters are translated |
| `export` prints "rate limited, sleeping Ns" | Datadog API rate limit | Nothing to do: requests are retried (a 429 waits for the reset, 5xx back off), up to five attempts |
| `export` says another export into the folder is running | One export per bundle folder at a time | Wait for it. If none is running, delete the `.dart-datadog-export.lock` file the message names |
| `convert` says the bundle is incomplete | An export was interrupted, so `export.json` is missing | Run `export` again into the same folder |
| `convert` says the folder is another source's bundle | `--bundle` points at, for example, a Sentry export | Pass the Datadog bundle, or convert with the source that exported it |
| `convert` refuses a folder with converted files but no report naming their source | Output from the older `dd2dash0`, or files of unknown origin | Move the folder aside and convert into a fresh one. There is deliberately no flag to adopt such a folder: convert could delete another source's assets and the next `apply` would destroy them in Dash0 |
| Many queries show "no data yet" | Dash0 exporter not running long enough, wrong dataset, or a resource attribute named differently | Check `DASH0_DATASET`; wait an hour; compare attribute names in the Dash0 explorer and add `tags` mappings |
| One metric shows "no data yet" everywhere | It comes from the Datadog Agent or has a different OTel name | Add a `host_metrics` mapping entry, or an OTel receiver that produces it |
| A query is rejected with a parse error | An unusual Datadog function or syntax | Fix the PromQL in the YAML; please share the original query with your Dash0 contact |
| A counter chart looks like a rate, or the reverse | Datadog has no type for that metric; the report notes "metric type unknown; assumed gauge" | Re-export (the type is read at export time), or edit the query to use `increase` or `rate` |
| `terraform plan` shows changes on every run | Someone edited the asset in the Dash0 UI | Make the change in the YAML instead, or copy the UI change back into it |
| A notification channel is not created | Its secret is not set | Add it to `notification_secrets` in `terraform.tfvars` |
| A synthetic check stays disabled after `apply` | Its basic-auth password or credential headers are not set, or it ran only from private locations | Set `synthetic_check_passwords` / `synthetic_check_headers`; private-only tests need a Dash0 private location |
| A synthetic test is missing from the export | Filtered out, or it is a browser test | Check --synthetic-filter and --synthetic-tags; browser tests are skipped by design |
| A converted synthetic check fails its test run | The target blocks Dash0's locations, the assertion differs, or the endpoint is internal | Read the failed assertion in the report; internal endpoints need a Dash0 private location |

## Command reference

| Command | What it does | Flags |
| --- | --- | --- |
| `export datadog` | Saves dashboards, monitors, synthetic tests and metric types and units from Datadog | `--out DIR` (default `datadog-export`), `--dashboard-filter TEXT` (repeatable), `--dashboard-id ID` (repeatable or comma-separated), `--monitor-tags TAGS`, `--synthetic-filter TEXT` (repeatable), `--synthetic-tags TAGS`, `--no-dashboards`, `--no-monitors`, `--no-synthetics` |
| `convert datadog` | Writes Dash0 YAML, the Terraform module and the report from a bundle | `--bundle DIR` (default `datadog-export`), `--out DIR` (default `dash0/datadog`), `--mapping FILE`, `--dataset NAME`, `--validate` |
| `migrate datadog` | `export` then `convert` in one run; output to `--out` (default `dash0/datadog`), the bundle to `--bundle` (default `datadog-export`) | All flags of both |
| `compare datadog` | Evaluates each monitor in Datadog and its check rule in Dash0 over the same window, and each synthetic test's latest Datadog result against a Dash0 test run | `--out DIR` (the convert output, default `dash0/datadog`), `--mapping FILE` |

| Environment variable | Used by | Purpose |
| --- | --- | --- |
| `DD_SITE` | export, compare | Datadog site, default `datadoghq.com` |
| `DD_API_KEY`, `DD_APP_KEY` | export, compare | Datadog read access |
| `DD_ACCESS_TOKEN` | export, compare | A personal or service access token, used instead of both keys |
| `DASH0_API_URL`, `DASH0_AUTH_TOKEN` | convert `--validate`, compare, Terraform | Dash0 API access |
| `DASH0_DATASET` | convert, compare | Target dataset; also the Terraform default unless `--dataset` is given |
| `SENTRY_AUTH_TOKEN`, `SENTRY_ORG` | export sentry | Sentry read access; token scopes in [Sentry (preview)](#sentry-preview) |
| `SENTRY_BASE_URL` | export sentry | Optional regional Sentry URL, for example `https://de.sentry.io` |
| `DART_ENV_FILE` | all | Path to a `.env` file other than `./.env` |
