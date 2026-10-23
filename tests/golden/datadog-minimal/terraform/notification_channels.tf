locals {
  # Found in Datadog monitor messages (@slack-..., @pagerduty-..., @email).
  notification_channels = {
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
