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

from .model import channel_display

PROVIDER_VERSION = "~> 1.6"
CHANNEL_FREQUENCY_MINUTES = 10   # every notification channel repeats at most this often


def hcl_key(s):
    k = re.sub(r"[^a-z0-9_]+", "_", s.lower()).strip("_")
    return k if k and not k[0].isdigit() else f"r_{k}"


def _hcl_str(s):
    return json.dumps(s)


def _map_lines(entries, indent="    "):
    """`key = value` lines with the `=` aligned the way `terraform fmt` does."""
    width = max((len(k) for k, _ in entries), default=0)
    return [f"{indent}{k.ljust(width)} = {v}" for k, v in entries]


def write(out_dir, source, dashboards, rules, channels, dataset, synthetics=()):
    """
    dashboards: [(key, filename)]
    rules:      [(key, filename, [channel_keys])]
    synthetics: [(key, filename, [channel_keys], {"basic_auth": bool, "live": bool})]
    channels:   {channel_key: {"type", "target", "id" or "handle", optional "display"}}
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
    Secrets for the notification channels found in {source.display} {source.channels_from},
    keyed by channel key (see notification_channels.tf). Slack: webhook URL,
    PagerDuty: integration key, Opsgenie: API key, webhook/Teams: URL.
    Channels without a secret are skipped, so `plan` works before you have them.
  EOT
  type        = map(string)
  default     = {{}}
  sensitive   = true
}}

variable "synthetic_check_passwords" {{
  description = <<-EOT
    Basic-auth passwords for migrated synthetic checks, keyed by check key (see
    synthetic_checks.tf). They are never written to the YAML files. A check that
    needs a password stays disabled until its password is set here.
  EOT
  type        = map(string)
  default     = {{}}
  sensitive   = true
}}

variable "synthetic_check_headers" {{
  description = <<-EOT
    Credential header values (Authorization, API keys, cookies) for migrated
    synthetic checks, keyed by check key and then header name. They are never
    written to the YAML files. A check stays disabled until all of its credential
    headers are set here.
  EOT
  type        = map(map(string))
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

    lines = ["locals {", f"  # Found in {source.display} {source.channels_from}.",
             "  notification_channels = {"]
    lines += _map_lines([(hcl_key(key), f"{{ type = {_hcl_str(c['type'])}, name = {_hcl_str(channel_display(c).lstrip('@'))}, "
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
    metadata = { name = "${each.value.name} (from __SOURCE_DISPLAY__)" }
    spec = {
      type      = each.value.type == "teams" ? "teams_webhook" : each.value.type
      config    = jsondecode(local.channel_config_json[each.key])
      frequency = "__CHANNEL_FREQUENCY__m"
    }
  })
}
''']
    _w(tf, "notification_channels.tf", "\n".join(lines).replace("__SOURCE_DISPLAY__", source.display)
       .replace("__CHANNEL_FREQUENCY__", str(CHANNEL_FREQUENCY_MINUTES)))

    lines = ["locals {", "  # key => YAML file under ../synthetic-checks and the notification channels it routes to",
             "  synthetic_checks = {"]
    lines += _map_lines([
        (hcl_key(key), f"{{ file = {_hcl_str(fn)}, channels = {json.dumps([hcl_key(c) for c in chans])}, "
                       f"basic_auth = {str(bool((extra or [{}])[0].get('basic_auth'))).lower()}, "
                       f"secret_headers = {json.dumps((extra or [{}])[0].get('secret_headers') or [])}, "
                       f"live = {str(bool((extra or [{}])[0].get('live', True))).lower()} }}")
        for key, fn, chans, *extra in synthetics])
    lines += ["  }", "",
              "  synthetic_check_docs = {",
              '    for k, v in local.synthetic_checks : k => yamldecode(file("${path.module}/../synthetic-checks/${v.file}"))',
              "  }", "",
              "  synthetic_check_channel_ids = {",
              "    for k, v in local.synthetic_checks : k => [",
              "      for c in v.channels : dash0_notification_channel.migrated[c].id",
              "      if contains(keys(dash0_notification_channel.migrated), c)",
              "    ]",
              "  }", "",
              "  # A check that needs a basic-auth password or credential headers is enabled only once they are set.",
              "  # Whether a secret is set is not itself secret, so `plan` still shows each check's YAML.",
              "  synthetic_check_enabled = {",
              "    for k, v in local.synthetic_checks : k => (",
              "      v.basic_auth || length(v.secret_headers) > 0",
              '      ? v.live && (!v.basic_auth || nonsensitive(lookup(var.synthetic_check_passwords, k, "") != "")) && alltrue([',
              '        for h in v.secret_headers : nonsensitive(lookup(lookup(var.synthetic_check_headers, k, {}), h, "") != "")',
              "      ])",
              "      : local.synthetic_check_docs[k].spec.enabled",
              "    )",
              "  }",
              "}", "",
              '''resource "dash0_synthetic_check" "migrated" {
  for_each = local.synthetic_checks

  # Synthetic checks take channel UUIDs in spec.notifications.channels.
  # Basic-auth passwords and credential headers come from var.synthetic_check_passwords
  # and var.synthetic_check_headers, never from the YAML.
  synthetic_check_yaml = yamlencode(merge(local.synthetic_check_docs[each.key], {
    spec = merge(local.synthetic_check_docs[each.key].spec, {
      enabled = local.synthetic_check_enabled[each.key]
      notifications = merge(local.synthetic_check_docs[each.key].spec.notifications, {
        channels = local.synthetic_check_channel_ids[each.key]
      })
      plugin = merge(local.synthetic_check_docs[each.key].spec.plugin, {
        spec = merge(local.synthetic_check_docs[each.key].spec.plugin.spec, {
          request = merge(local.synthetic_check_docs[each.key].spec.plugin.spec.request, try({
            basicAuthentication = merge(local.synthetic_check_docs[each.key].spec.plugin.spec.request.basicAuthentication, {
              password = lookup(var.synthetic_check_passwords, each.key, "")
            })
            }, {}), {
            headers = [
              for h in try(local.synthetic_check_docs[each.key].spec.plugin.spec.request.headers, []) :
              contains(local.synthetic_checks[each.key].secret_headers, h.name)
              ? merge(h, { value = lookup(lookup(var.synthetic_check_headers, each.key, {}), h.name, "") })
              : h
            ]
          })
        })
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
            ex.append(f'  # {hcl_key(key)} = "..."   # {c["type"]} for {channel_display(c)}')
    ex.append("}")
    auth = [hcl_key(k) for k, _, _, *x in synthetics if x and x[0].get("basic_auth")]
    if auth:
        ex += ["", "# Basic-auth passwords for synthetic checks (never written to the YAML files)",
               "synthetic_check_passwords = {"] + [f'  # {k} = "..."' for k in auth] + ["}"]
    hdrs = [(hcl_key(k), x[0]["secret_headers"]) for k, _, _, *x in synthetics if x and x[0].get("secret_headers")]
    if hdrs:
        ex += ["", "# Credential headers for synthetic checks (never written to the YAML files)",
               "synthetic_check_headers = {"]
        for k, names in hdrs:
            ex += [f"  # {k} = {{"] + [f'  #   {_hcl_str(n)} = "..."' for n in names] + ["  # }"]
        ex.append("}")
    _w(tf, "terraform.tfvars.example", "\n".join(ex) + "\n")
    return tf


def _w(d, name, content):
    with open(os.path.join(d, name), "w") as f:
        f.write(content)
