# Migrating Datadog dashboards and monitors to Dash0 with dd2dash0

Last updated: October 21, 2026

`dd2dash0` exports your Datadog dashboards and monitors, translates them to Dash0 dashboards and check rules on top of your OpenTelemetry data, and writes a Terraform module that manages them. This guide takes a team from first export to cutover.

## The workflow at a glance

A typical migration takes six steps, and only the last one changes what on-call engineers see.

1. **Dual-ship telemetry.** Add a Dash0 exporter next to the Datadog exporter in your OpenTelemetry Collector so both platforms receive the same data.
2. **Export.** `dd2dash0 export` saves your Datadog dashboards, monitors and metric metadata as JSON.
3. **Convert and validate.** `dd2dash0 convert --validate` writes Dash0 dashboards, check rules, a Terraform module and a migration report, and runs every translated query against Dash0.
4. **Review.** Work through the report: fix what it flags, adjust the mapping file if names differ, and re-run convert.
5. **Apply.** `terraform apply` creates everything in Dash0. From here on, dashboards and alerts change through pull requests.
6. **Cut over.** Route on-call to Dash0, retire the Datadog monitors, and remove the Datadog exporter from the Collector.

Steps 2 to 4 are repeatable. Re-running them is safe and is the normal way to pick up changes people make in Datadog before cutover.

## Before you start

The tool assumes your telemetry is OpenTelemetry: services instrumented with OTel SDKs or auto-instrumentation, sent through an OTel Collector that uses the `datadog` exporter today. Translated queries select the original OTel metrics, spans and logs in Dash0, so this is what lets them return the same numbers.

**If some data comes from the Datadog Agent** (Agent integrations such as `postgresql.*` or `redis.*`, or DogStatsD custom metrics), plan to replace those sources with OTel receivers first. The tool still translates those queries, but validation will show them as empty until an OTel source exists, and you will usually add a mapping entry for each renamed metric.

**Tools**

| Tool | Version | Used for |
| --- | --- | --- |
| Python | 3.9 or later, with `requests` and `PyYAML` | Running the CLI |
| Terraform | 1.5 or later | Applying the generated module |
| Dash0 CLI (optional) | Any recent | `dash0 apply` for teams not using Terraform |

**Credentials**

| Key | Where to create it | Permissions needed |
| --- | --- | --- |
| Datadog API key | Organization Settings, API Keys | Any API key |
| Datadog application key | Organization Settings, Application Keys | `dashboards_read`, `monitors_read`, `metrics_read` |
| Dash0 auth token | Dash0 Settings, Auth Tokens | Query the target dataset; create and update dashboards, check rules and notification channels |

The Datadog keys only need read access: the tool never changes anything in Datadog.

**Decide up front**

- Which Dash0 dataset the migrated assets go into (for example one per environment).
- Which dashboards and monitors are worth migrating. Exporting by team tag or title keeps the first run small and reviewable.

## Install and configure

Unpack the `dd2dash0` folder your Dash0 team shared, install the two dependencies, and put credentials in a `.env` file next to the tool.

```bash
cd dd2dash0
pip3 install -r requirements.txt
```

Create `.env` from `.env.example` (the tool also reads these from the environment, which is the better option in CI):

```bash
DD_SITE=datadoghq.com          # datadoghq.eu, us3.datadoghq.com, us5.datadoghq.com, ap1.datadoghq.com ...
DD_API_KEY=...
DD_APP_KEY=...
DASH0_API_URL=https://api.<region>.aws.dash0.com
DASH0_AUTH_TOKEN=auth_...
DASH0_DATASET=default
```

Run the tool with the wrapper script or as a Python module; both take the same arguments:

```bash
./dd2dash0.sh --help
python3 -m dd2dash0 --help
```

Keep `.env` out of version control. The generated output, by contrast, is meant to be committed: it becomes the source of truth for your Dash0 dashboards and alerts.

## Step 1: Export from Datadog

`export` saves a self-contained bundle: one JSON file per dashboard, all matching monitors, and the Datadog type (count, gauge, distribution) of every metric they reference. The type decides how each query is translated, so always convert from a fresh export.

```bash
./dd2dash0.sh export --out datadog-export \
  --dashboard-filter "payments" \
  --dashboard-filter "checkout" \
  --dashboard-id abc-123-xyz,def-456-uvw \
  --monitor-tags team:payments
```

| Flag | Effect |
| --- | --- |
| `--dashboard-filter TEXT` | Dashboards whose title contains TEXT (case-insensitive). Repeat the flag for several filters. |
| `--dashboard-id ID` | Specific dashboards by id, the part of the Datadog URL after `/dashboard/` (for example `abc-123-xyz`). Repeat the flag or comma-separate. Unknown ids print a warning. |
| `--monitor-tags TAGS` | Only monitors carrying all of these tags, for example `team:payments` or `team:payments,env:prod`. Omit to export all. |
| `--out DIR` | Where the bundle goes (default `datadog-export`). |

Title filters and ids combine: a dashboard is exported when it matches any filter or any id. With neither flag, every dashboard is exported.

Migrating one team at a time works well: each team reviews its own report and owns its own pull request. The bundle contains no secrets, so it can also be exported by the customer and sent to whoever runs the conversion.

## Step 2: Convert and validate

`convert` turns the bundle into Dash0 assets. With `--validate`, it also sends every translated query to the Dash0 query API and records whether it parsed and returned data.

```bash
./dd2dash0.sh convert --bundle datadog-export --out dash0 --dataset production --validate
```

It writes:

```text
dash0/
├── dashboards/*.yaml          Perses dashboards, one per Datadog dashboard
├── check-rules/*.yaml         one PrometheusRule per Datadog monitor
├── terraform/                 Terraform module that manages both
├── migration-report.md        what was translated, approximated or flagged
└── migration-report.json      the same, for scripts
```

Dashboards land in a `/Migrated from Datadog` folder in Dash0. Each check rule carries the Datadog monitor id and tags as labels, so you can always trace a rule back to its source.

To export, convert and validate in a single run, use `migrate`, which accepts the flags of both steps:

```bash
./dd2dash0.sh migrate --out dash0 --monitor-tags team:payments --validate
```

Run validation after the Dash0 exporter has been sending data for at least an hour. Queries over metrics that have no data yet show as empty, which is easy to confuse with a naming problem.

## Step 3: Review the migration report

Open `dash0/migration-report.md`. It opens with totals, then lists every monitor and every widget with its original Datadog query, the PromQL it became, a status, and the validation result.

| Status | Meaning | What to do |
| --- | --- | --- |
| Translated | Same semantics as in Datadog | Spot-check a few, nothing else |
| Approximated | Works, with a small difference the note describes (for example a dropped smoothing function) | Read the note and accept it or edit the YAML |
| Needs review | No safe automatic equivalent. Dashboards get a Markdown placeholder panel explaining why; monitors get a check rule created **disabled** | Rebuild by hand, then enable |

| Validation result | Meaning | What to do |
| --- | --- | --- |
| Returns data | Dash0 accepted the query and found series | Nothing |
| No data yet | Valid PromQL, no matching series | Expected for week-over-week comparisons, new metrics or rare events; otherwise check names with the mapping file |
| Rejected | Dash0 returned a parse or evaluation error | Fix the YAML or the mapping and re-run convert |

A good working pattern:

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
| `variables.tf` | `dataset` and the sensitive `notification_secrets` map |
| `dashboards.tf` | One `dash0_dashboard` per YAML file, via `for_each` |
| `check_rules.tf` | One `dash0_check_rule` per YAML file, with notification channel ids merged in |
| `notification_channels.tf` | Channels recovered from monitor messages |
| `outputs.tf` | Links to every dashboard and rule created |

```bash
cd dash0/terraform
export DASH0_API_URL=https://api.<region>.aws.dash0.com
export DASH0_AUTH_TOKEN=auth_...
terraform init
terraform plan
terraform apply
```

**Notification channels.** The tool reads `@slack-…`, `@pagerduty-…`, `@opsgenie-…`, `@webhook-…`, `@teams-…` and e-mail handles from monitor messages and creates one Dash0 channel per handle. E-mail channels are created right away. The others need a secret (Slack webhook URL, PagerDuty integration key, Opsgenie API key, webhook URL), so they are only created once you add it. Copy `terraform.tfvars.example` to `terraform.tfvars` and fill it in, or pass the map through `TF_VAR_notification_secrets` from your secret store. Until then, `plan` and `apply` work and the rules simply have no routing.

**State and CI.** Before the first real apply, add a remote backend (S3, GCS, Terraform Cloud) so the team shares state, and run `plan` on pull requests and `apply` on merge. After that, change dashboards and alerts through the repository, not the Dash0 UI, or the next apply will revert the UI edits.

**Not using Terraform?** The same YAML works with the Dash0 CLI: `dash0 apply -f dash0/dashboards/` and `dash0 apply -f dash0/check-rules/`.

## Optional: spot-check alerts with compare

`compare` checks that a migrated alert sees the same numbers as the Datadog monitor it came from. `--validate` proves a query runs; `compare` proves it returns the right values.

```bash
./dd2dash0.sh compare --out dash0
```

For each translated monitor it evaluates the Datadog monitor query in Datadog and the check rule expression in Dash0 over the same clock-aligned window, then prints both values per group with the difference:

```text
Payment failures spiking
  adyen      datadog=   20  dash0=   21  Δ 5%
  stripe     datadog=    0  dash0=    0  Δ 0%
```

- Matching values mean the Dash0 rule will cross its threshold when the Datadog monitor does.
- A group on one side only, or a large gap, usually points to a tag or attribute name mismatch: fix it with a mapping entry and re-run convert.
- Small counts can differ by one or two because PromQL extrapolates counter increases.
- It is a snapshot of current values, so results are most telling while there is real traffic or errors to measure.
- Metric and log monitors are checked; change, anomaly and needs-review monitors are skipped.

It needs both platforms receiving the same data, the Dash0 token, and a Datadog application key with the `timeseries_query` scope (plus `logs_read_data` to check log monitors).

## Customizing mappings

The tool has to work out which OTel name each Datadog name came from. Its defaults match the Datadog exporter's standard behaviour. When your naming differs, pass a mapping file with `--mapping`; it only needs the entries that differ, and everything else keeps the default.

```yaml
# mapping.yaml
tags:
  # services set deployment.environment instead of deployment.environment.name
  env: deployment.environment
  # a Datadog tag that came from a custom OTel resource attribute
  team: team.name

host_metrics:
  # point a Datadog Agent-style metric the defaults don't cover at an OTel metric
  system.io.util:
    otel: system.disk.io_time
    kind: counter
    scale: 100

apm_operations:
  # trace.<operation> name -> span kind filter
  rack.request: SERVER

# labels matched case-sensitively; every other tag value is matched case-insensitively
case_sensitive_labels: [service_name, deployment_environment_name, host_name, service_version]
```

```bash
./dd2dash0.sh convert --bundle datadog-export --out dash0 --mapping mapping.yaml --validate
```

| Section | Maps | Default examples |
| --- | --- | --- |
| `tags` | Datadog tag to OTel attribute | `service` to `service.name`, `env` to `deployment.environment.name`, `host` to `host.name`, `version` to `service.version`, `kube_namespace` to `k8s.namespace.name` |
| `apm_tags` | Tags on `trace.*` metrics | `resource_name` to `dash0.operation.name`, `http.status_code` to `http.response.status_code` |
| `apm_operations` | `trace.<operation>` to span kind | `http.server.request` to SERVER, `http.client.request` to CLIENT |
| `host_metrics` | Agent-style host metrics to OTel hostmetrics | `system.cpu.user` to `system.cpu.utilization` with `cpu.mode=user`, times 100 |
| `log_fields` | Log search facets to OTel log fields | `service` to `service.name`, `host` to `host.name` |
| `log_status` | Log `status:` values to severity ranges | `error` to ERROR or FATAL, `warn` to WARN |
| `case_sensitive_labels` | Labels compared exactly | Resource identity labels |

A `host_metrics` entry takes `otel` (the metric), optional `filters` (extra label matchers; a value starting with `~` is a regex), `scale` (a multiplier) and `kind: counter` for cumulative counters. For anything more complex, `expr` takes a full PromQL template where `{agg}`, `{by}` and `{filters}` are filled in from the original query.

The quickest way to find the right names is to query Dash0 directly, for example `count by (otel_metric_name) ({otel_metric_name=~"system.*"})`, or to browse the metric in the Dash0 Metrics explorer.

## What translates

Most metric, APM and log content translates directly; Datadog-only features are flagged, never guessed.

| Datadog | Dash0 | Status |
| --- | --- | --- |
| OTel metric sent through the exporter (`orders.placed`) | `{otel_metric_name="orders.placed"}` | Translated |
| Count metrics with `.as_count()` / `.as_rate()` | `increase(...)` / `rate(...)` | Translated |
| Distributions (OTel histograms): `p95:` `avg:` `count:` `sum:` | `histogram_quantile` / `histogram_avg` / `histogram_count` / `histogram_sum` | Translated |
| Tags `service`, `env`, `host`, `version` and other tags | OTel attributes as labels (`service_name`, `payment_provider` …) | Translated |
| `otel.`-prefixed metrics | The original OTel metric | Translated |
| Agent-style host metrics (`system.cpu.user`, `system.load.1`, `system.mem.usable`, `system.net.bytes_rcvd` …) | OTel hostmetrics | Translated |
| APM `trace.<op>.hits` / `.errors` / latency | Dash0 span metrics `dash0.spans` / `dash0.spans.red` | Translated |
| Log searches (`service:x status:error @attr:v "text"`) | `dash0.logs` counts, or LogTable filters | Translated |
| Template variables (`$env`) | Dash0 filter variables | Translated |
| Formulas and comparisons, `top()`, `week_before()`, `timeshift()`, `per_second()`, `per_minute()`, `abs()`, `default_zero()`, `count_nonzero()` … | PromQL arithmetic, `topk` / `bottomk`, `offset`, `rate`, `or vector(0)`, `count` … | Translated |
| Metric, query, log and `pct_change` / `change` monitors with warning and critical thresholds | Check rules with degraded and failed thresholds | Translated |
| `@slack-`, `@pagerduty-`, `@opsgenie-`, `@webhook-`, `@teams-`, e-mail handles | Dash0 notification channels | Translated |
| Timeseries, query value, toplist, table, pie / sunburst, note, group, log stream widgets | TimeSeriesChart, StatChart, TimeSeriesTable, PieChart, Markdown, grid sections, LogTable | Translated |
| `cumsum()`, `diff()`, smoothing functions, heatmap / distribution / change widgets, ratio formulas in single-value widgets, `min:` / `max:` on distributions | Closest PromQL equivalent | Approximated |
| `anomalies()`, `forecast()`, `outliers()` | Base query translated, rule created disabled | Needs review |
| Composite, service check, synthetics, SLO, event, process and RUM monitors | Not converted; the report suggests the Dash0 equivalent | Needs review |
| Host map, SLO, service summary, event stream, iframe and image widgets | Markdown placeholder panel | Needs review |
| Log aggregations over a measure (anything other than count) | Not converted | Needs review |

Monitor options without a check-rule equivalent (`notify_no_data`, `evaluation_delay`, `renotify_interval` and similar) are listed per monitor in the report so you can decide how to handle them.

## Known differences

These are expected and worth telling the team about before cutover, so nobody mistakes them for migration bugs.

| Area | What you will see | Why |
| --- | --- | --- |
| Counter values | Small counts can differ by one or two | PromQL `increase()` extrapolates to the edges of the window; Datadog sums exact counts |
| Tag value case | Filters use case-insensitive regexes such as `sku=~"(?i)sku-003"` | Datadog lowercases tag values; OTel keeps the original case |
| Log counts | Dash0 can show an extra ungrouped series | If the dataset turns span exception events into logs, those appear in `dash0.logs` with the body `exception` |
| Host metric labels | Labels such as `cpu_mode` and `system_memory_state` | Dash0 stores hostmetrics with current semantic-convention names; the mapping handles this |
| Agent-only metrics | Some Datadog metrics have no OTel source | Metrics only the Datadog Agent produces need an OTel receiver or a mapping entry |
| Check rule names | Rules appear as `datadog - <monitor name>` | Dash0 shows PrometheusRule check rules as group name and alert name |
| Long windows | Rules over more than 70 minutes evaluate every 5 minutes | A Dash0 requirement; the tool sets it automatically |
| Percentiles | Datadog p95 can be missing while Dash0 has it | Datadog only computes percentiles on a distribution after they are enabled on that metric |
| Percentile values | p95 / p99 can differ by up to one histogram bucket width (for example 0.25 s in Datadog vs 0.36 s in Dash0) | Both estimate from the same OTel buckets: Datadog's sketch conversion lands on bucket edges, PromQL interpolates inside the bucket. Finer bucket boundaries shrink the gap |

## Troubleshooting

| Symptom | Likely cause | Fix |
| --- | --- | --- |
| `export` fails with 403 | Application key missing a scope | Add the scopes listed under Before you start |
| `export` fails with 404 or connection errors | Wrong `DD_SITE` | Use the site from your Datadog URL, for example `datadoghq.eu` or `us5.datadoghq.com` |
| Many queries show "no data yet" | Dash0 exporter not running long enough, wrong dataset, or a resource attribute named differently | Check `DASH0_DATASET`; wait an hour; compare attribute names in the Dash0 explorer and add `tags` mappings |
| One metric shows "no data yet" everywhere | It comes from the Datadog Agent or has a different OTel name | Add a `host_metrics` mapping entry, or an OTel receiver that produces it |
| A query is rejected with a parse error | An unusual Datadog function or syntax | Fix the PromQL in the YAML; please share the original query with your Dash0 contact |
| A counter chart looks like a rate, or the reverse | Datadog metadata had no type for that metric | Re-export (the type is read at export time), or edit the query to use `increase` or `rate` |
| `terraform plan` shows changes on every run | Someone edited the asset in the Dash0 UI | Make the change in the YAML instead, or copy the UI change back into it |
| A notification channel is not created | Its secret is not set | Add it to `notification_secrets` in `terraform.tfvars` |

## Command reference

| Command | What it does | Flags |
| --- | --- | --- |
| `export` | Saves dashboards, monitors and metric types from Datadog | `--out DIR` (default `datadog-export`), `--dashboard-filter TEXT` (repeatable), `--dashboard-id ID` (repeatable or comma-separated), `--monitor-tags TAGS` |
| `convert` | Writes Dash0 YAML, the Terraform module and the report from a bundle | `--bundle DIR` (default `datadog-export`), `--out DIR` (default `dash0`), `--mapping FILE`, `--dataset NAME`, `--validate` |
| `migrate` | `export` then `convert` in one run; the bundle goes to `<out>/datadog-export` | All flags of both |
| `compare` | Evaluates each monitor in Datadog and its check rule in Dash0 over the same window and prints both values | `--out DIR` (the convert output) |

| Environment variable | Used by | Purpose |
| --- | --- | --- |
| `DD_SITE` | export, compare | Datadog site, default `datadoghq.com` |
| `DD_API_KEY`, `DD_APP_KEY` | export, compare | Datadog read access |
| `DASH0_API_URL`, `DASH0_AUTH_TOKEN` | convert `--validate`, compare, Terraform | Dash0 API access |
| `DASH0_DATASET` | convert, compare | Target dataset; also the Terraform default unless `--dataset` is given |
| `DD2DASH0_ENV_FILE` | all | Path to a `.env` file other than `./.env` |
