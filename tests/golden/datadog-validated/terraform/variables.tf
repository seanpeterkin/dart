variable "dataset" {
  description = "Dash0 dataset the migrated assets are created in."
  type        = string
  default     = "golden"
}

variable "notification_secrets" {
  description = <<-EOT
    Secrets for the notification channels found in Datadog alert messages,
    keyed by channel key (see notification_channels.tf). Slack: webhook URL,
    PagerDuty: integration key, Opsgenie: API key, webhook/Teams: URL.
    Channels without a secret are skipped, so `plan` works before you have them.
  EOT
  type        = map(string)
  default     = {}
  sensitive   = true
}

variable "synthetic_check_passwords" {
  description = <<-EOT
    Basic-auth passwords for migrated synthetic checks, keyed by check key (see
    synthetic_checks.tf). They are never written to the YAML files. A check that
    needs a password stays disabled until its password is set here.
  EOT
  type        = map(string)
  default     = {}
  sensitive   = true
}

variable "synthetic_check_headers" {
  description = <<-EOT
    Credential header values (Authorization, API keys, cookies) for migrated
    synthetic checks, keyed by check key and then header name. They are never
    written to the YAML files. A check stays disabled until all of its credential
    headers are set here.
  EOT
  type        = map(map(string))
  default     = {}
  sensitive   = true
}
