# Datadog → Dash0 migration report

| | Total | ✅ Translated | 🟡 Approximated | 🔴 Needs review |
|---|---|---|---|---|
| Dashboards | 1 | | | |
| Widgets | 1 | 0 | 1 | 0 |
| Alerts | 0 | 0 | 0 | 0 |
| Synthetic tests | 0 | 0 | 0 | 0 |

Legend: ✅ same semantics · 🟡 works, small semantic difference noted · 🔴 placeholder created, a human should finish it

## Notification channels

None found in alert messages.

## Alerts → check rules

## Dashboards

### Minimal  →  `dashboards/minimal.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Requests | timeseries | 🟡  | metric type of `app.requests` unknown; assumed gauge (a counter would need increase/rate) |

<details><summary>Query translations</summary>

- **Requests**  
  Datadog: `sum:app.requests{*}`  
  Dash0: `sum (avg_over_time({otel_metric_name="app.requests"}[$__interval]))`

</details>
