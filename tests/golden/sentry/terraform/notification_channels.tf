locals {
  # Found in Sentry alert workflows.
  notification_channels = {
    email_jane_example_com      = { type = "email_v2", name = "jane@example.com", target = "jane@example.com" }
    email_omar_example_com      = { type = "email_v2", name = "omar@example.com", target = "omar@example.com" }
    opsgenie_4_platform         = { type = "opsgenie", name = "Opsgenie Platform (integration 4)", target = "Platform" }
    pagerduty_2_backend_on_call = { type = "pagerduty", name = "PagerDuty Backend on-call (integration 2)", target = "Backend on-call" }
    slack_1_backend_alerts      = { type = "slack", name = "Slack #backend-alerts (integration 1)", target = "backend-alerts" }
    teams_3_web_oncall          = { type = "teams", name = "Microsoft Teams web-oncall (integration 3)", target = "web-oncall" }
  }
}

locals {
  # Each channel type has a differently shaped config, so they are built as JSON
  # strings (one type for every branch) and decoded in the resource.
  channel_config_json = {
    for k, c in local.notification_channels : k => (
      c.type == "slack" ? jsonencode({ channel = "#${c.target}", webhookURL = lookup(var.notification_secrets, k, "") }) :
      c.type == "pagerduty" ? jsonencode({ key = lookup(var.notification_secrets, k, ""), url = "https://events.pagerduty.com/v2/enqueue" }) :
      c.type == "opsgenie" ? jsonencode({ apiKey = lookup(var.notification_secrets, k, ""), instance = "us" }) :
      c.type == "email_v2" ? jsonencode({ recipients = [c.target], plaintext = false }) :
      jsonencode({ url = lookup(var.notification_secrets, k, "") })
    )
  }
}

resource "dash0_notification_channel" "migrated" {
  # email needs no secret; everything else is created once its secret is set
  for_each = {
    for k, c in local.notification_channels : k => c
    if c.type == "email_v2" || contains(nonsensitive(keys(var.notification_secrets)), k)
  }

  notification_channel_yaml = yamlencode({
    kind     = "Dash0NotificationChannel"
    metadata = { name = "${each.value.name} (from Sentry)" }
    spec = {
      type      = each.value.type == "teams" ? "teams_webhook" : each.value.type
      config    = jsondecode(local.channel_config_json[each.key])
      frequency = "10m"
    }
  })
}
