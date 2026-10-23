locals {
  # Found in Datadog monitor messages (@slack-..., @pagerduty-..., @email).
  notification_channels = {
    oncall_example_com        = { type = "email_v2", name = "oncall@example.com", target = "oncall@example.com" }
    opsgenie_payments         = { type = "opsgenie", name = "opsgenie-payments", target = "payments" }
    pagerduty_checkout_oncall = { type = "pagerduty", name = "pagerduty-checkout-oncall", target = "checkout-oncall" }
    slack_ops_alerts          = { type = "slack", name = "slack-ops-alerts", target = "ops-alerts" }
    teams_checkout_channel    = { type = "teams", name = "teams-checkout-channel", target = "checkout-channel" }
    webhook_incident_bot      = { type = "webhook", name = "webhook-incident-bot", target = "incident-bot" }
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
    metadata = { name = "${each.value.name} (from Datadog)" }
    spec = {
      type      = each.value.type == "teams" ? "teams_webhook" : each.value.type
      config    = jsondecode(local.channel_config_json[each.key])
      frequency = "10m"
    }
  })
}
