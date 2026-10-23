# Datadog → Dash0 migration report

| | Total | ✅ Translated | 🟡 Approximated | 🔴 Needs review |
|---|---|---|---|---|
| Dashboards | 1 | | | |
| Widgets | 1 | 1 | 0 | 0 |
| Monitors | 0 | 0 | 0 | 0 |
| Synthetic tests | 0 | 0 | 0 | 0 |

Legend: ✅ same semantics · 🟡 works, small semantic difference noted · 🔴 placeholder created, a human should finish it

## Notification channels

None found in monitor messages.

## Monitors → check rules

## Dashboards

### Minimal  →  `dashboards/minimal.yaml`
| Widget | Type | Status | Notes |
|---|---|---|---|
| Requests | timeseries | ✅  |  |

<details><summary>Query translations</summary>

- **Requests**  
  DD: `sum:app.requests{*}`  
  Dash0: `sum ({otel_metric_name="app.requests"})`

</details>
