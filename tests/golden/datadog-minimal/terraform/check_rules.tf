locals {
  # key => YAML file under ../check-rules and the notification channels it routes to
  check_rules = {
  }

  check_rule_docs = {
    for k, v in local.check_rules : k => yamldecode(file("${path.module}/../check-rules/${v.file}"))
  }

  # Only channels that were actually created (have a secret) are wired in.
  check_rule_channel_ids = {
    for k, v in local.check_rules : k => [
      for c in v.channels : dash0_notification_channel.migrated[c].id
      if contains(keys(dash0_notification_channel.migrated), c)
    ]
  }
}

resource "dash0_check_rule" "migrated" {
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
