"""
Emit a Terraform root module that manages the converted assets with the
official dash0hq/dash0 provider.

Layout (all paths relative to the output directory):
  dashboards/*.yaml          Perses dashboards   (also usable with `dash0 apply -f`)
  check-rules/*.yaml         PrometheusRule docs (also usable with `dash0 apply -f`)
  synthetic-checks/*.yaml    Dash0SyntheticCheck docs (also usable with `dash0 apply -f`)
  terraform/*.tf             this module; reads the YAML above with file()

Keeping the YAML as plain files means engineers edit dashboards and rules as
YAML in code review, and the HCL stays a thin, generated index.
"""
import json
import os
import re

PROVIDER_VERSION = "~> 1.6"


def hcl_key(s):
    k = re.sub(r"[^a-z0-9_]+", "_", s.lower()).strip("_")
    return k if k and not k[0].isdigit() else f"r_{k}"


def _hcl_str(s):
    return json.dumps(s)


def _map_lines(entries, indent="    "):
    """`key = value` lines with the `=` aligned the way `terraform fmt` does."""
    width = max((len(k) for k, _ in entries), default=0)
    return [f"{indent}{k.ljust(width)} = {v}" for k, v in entries]


def write(out_dir, dashboards, rules, channels, dataset, synthetics=()):
    """
    dashboards: [(key, filename)]
    rules:      [(key, filename, [channel_keys])]
    synthetics: [(key, filename, [channel_keys])]
    channels:   {channel_key: {"type", "target", "handle"}}
    """
    tf = os.path.join(out_dir, "terraform")
    os.makedirs(tf, exist_ok=True)

    _w(tf, "versions.tf", f'''terraform {{
  required_version = ">= 1.5"
  required_providers {{
    dash0 = {{
      source  = "dash0hq/dash0"
      version = "{PROVIDER_VERSION}"
    }}
  }}
}}
''')

    _w(tf, "provider.tf", '''# Credentials come from the environment (or a dash0 CLI profile):
#   export DASH0_API_URL=https://api.<region>.aws.dash0.com
#   export DASH0_AUTH_TOKEN=auth_...
provider "dash0" {
  dataset = var.dataset
}
''')

    _w(tf, "variables.tf", f'''variable "dataset" {{
  description = "Dash0 dataset the migrated assets are created in."
  type        = string
  default     = {_hcl_str(dataset or "default")}
}}

variable "notification_secrets" {{
  description = <<-EOT
    Secrets for the notification channels found in Datadog monitor messages,
    keyed by channel key (see notification_channels.tf). Slack: webhook URL,
    PagerDuty: integration key, Opsgenie: API key, webhook/Teams: URL.
    Channels without a secret are skipped, so `plan` works before you have them.
  EOT
  type        = map(string)
  default     = {{}}
  sensitive   = true
}}
''')

    lines = ["locals {", "  # key => YAML file under ../dashboards", "  dashboards = {"]
    lines += _map_lines([(hcl_key(key), _hcl_str(fn)) for key, fn in dashboards])
    lines += ["  }", "}", "", '''resource "dash0_dashboard" "migrated" {
  for_each       = local.dashboards
  dashboard_yaml = file("${path.module}/../dashboards/${each.value}")
}
''']
    _w(tf, "dashboards.tf", "\n".join(lines))

    lines = ["locals {", "  # key => YAML file under ../check-rules and the notification channels it routes to",
             "  check_rules = {"]
    lines += _map_lines([(hcl_key(key), f"{{ file = {_hcl_str(fn)}, channels = {json.dumps([hcl_key(c) for c in chans])} }}")
                         for key, fn, chans in rules])
    lines += ["  }", "",
              "  check_rule_docs = {",
              '    for k, v in local.check_rules : k => yamldecode(file("${path.module}/../check-rules/${v.file}"))',
              "  }", "",
              "  # Only channels that were actually created (have a secret) are wired in.",
              "  check_rule_channel_ids = {",
              "    for k, v in local.check_rules : k => [",
              "      for c in v.channels : dash0_notification_channel.migrated[c].id",
              "      if contains(keys(dash0_notification_channel.migrated), c)",
              "    ]",
              "  }",
              "}", "",
              '''resource "dash0_check_rule" "migrated" {
  for_each = local.check_rules

  # The rule YAML is used as-is; the channel ids are merged into
  # metadata.annotations, which the provider copies onto the rule.
  check_rule_yaml = yamlencode(merge(local.check_rule_docs[each.key], {
    metadata = merge(local.check_rule_docs[each.key].metadata, {
      annotations = merge(
        try(local.check_rule_docs[each.key].metadata.annotations, {}),
        length(local.check_rule_channel_ids[each.key]) > 0
        ? { "dash0.com/notification-channel-ids" = join(",", local.check_rule_channel_ids[each.key]) }
        : {}
      )
    })
  }))
}
''']
    _w(tf, "check_rules.tf", "\n".join(lines))

    lines = ["locals {", "  # Found in Datadog monitor messages (@slack-..., @pagerduty-..., @email).",
             "  notification_channels = {"]
    lines += _map_lines([(hcl_key(key), f"{{ type = {_hcl_str(c['type'])}, name = {_hcl_str(c['handle'].lstrip('@'))}, "
                                         f"target = {_hcl_str(c['target'])} }}")
                         for key, c in sorted(channels.items())])
    lines += ["  }", "}", "", '''locals {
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
''']
    _w(tf, "notification_channels.tf", "\n".join(lines))

    lines = ["locals {", "  # key => YAML file under ../synthetic-checks and the notification channels it routes to",
             "  synthetic_checks = {"]
    lines += _map_lines([(hcl_key(key), f"{{ file = {_hcl_str(fn)}, channels = {json.dumps([hcl_key(c) for c in chans])} }}")
                         for key, fn, chans in synthetics])
    lines += ["  }", "",
              "  synthetic_check_docs = {",
              '    for k, v in local.synthetic_checks : k => yamldecode(file("${path.module}/../synthetic-checks/${v.file}"))',
              "  }", "",
              "  synthetic_check_channel_ids = {",
              "    for k, v in local.synthetic_checks : k => [",
              "      for c in v.channels : dash0_notification_channel.migrated[c].id",
              "      if contains(keys(dash0_notification_channel.migrated), c)",
              "    ]",
              "  }",
              "}", "",
              '''resource "dash0_synthetic_check" "migrated" {
  for_each = local.synthetic_checks

  # Synthetic checks take channel UUIDs in spec.notifications.channels.
  synthetic_check_yaml = yamlencode(merge(local.synthetic_check_docs[each.key], {
    spec = merge(local.synthetic_check_docs[each.key].spec, {
      notifications = merge(local.synthetic_check_docs[each.key].spec.notifications, {
        channels = local.synthetic_check_channel_ids[each.key]
      })
    })
  }))
}
''']
    _w(tf, "synthetic_checks.tf", "\n".join(lines))

    _w(tf, "outputs.tf", '''output "dashboard_urls" {
  value = { for k, d in dash0_dashboard.migrated : k => d.url }
}

output "check_rule_urls" {
  value = { for k, r in dash0_check_rule.migrated : k => r.url }
}

output "synthetic_check_urls" {
  value = { for k, s in dash0_synthetic_check.migrated : k => s.url }
}
''')

    ex = ["# Copy to terraform.tfvars and fill in. Never commit real secrets.", "notification_secrets = {"]
    for key, c in sorted(channels.items()):
        if c["type"] != "email_v2":
            ex.append(f'  # {hcl_key(key)} = "..."   # {c["type"]} for {c["handle"]}')
    ex.append("}")
    _w(tf, "terraform.tfvars.example", "\n".join(ex) + "\n")
    return tf


def _w(d, name, content):
    with open(os.path.join(d, name), "w") as f:
        f.write(content)
