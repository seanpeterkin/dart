locals {
  # key => YAML file under ../synthetic-checks and the notification channels it routes to
  synthetic_checks = {
    checkout_api_health   = { file = "checkout-api-health.yaml", channels = ["slack_ops_alerts"], basic_auth = true, live = true }
    orders_api_with_token = { file = "orders-api-with-token.yaml", channels = [], basic_auth = false, live = false }
    status_page           = { file = "status-page.yaml", channels = [], basic_auth = false, live = true }
    search_api            = { file = "search-api.yaml", channels = [], basic_auth = false, live = true }
  }

  synthetic_check_docs = {
    for k, v in local.synthetic_checks : k => yamldecode(file("${path.module}/../synthetic-checks/${v.file}"))
  }

  synthetic_check_channel_ids = {
    for k, v in local.synthetic_checks : k => [
      for c in v.channels : dash0_notification_channel.migrated[c].id
      if contains(keys(dash0_notification_channel.migrated), c)
    ]
  }

  # A check that needs a basic-auth password is enabled only once the password is set.
  synthetic_check_enabled = {
    for k, v in local.synthetic_checks : k => (
      v.basic_auth ? v.live && lookup(var.synthetic_check_passwords, k, "") != "" : local.synthetic_check_docs[k].spec.enabled
    )
  }
}

resource "dash0_synthetic_check" "migrated" {
  for_each = local.synthetic_checks

  # Synthetic checks take channel UUIDs in spec.notifications.channels.
  # Basic-auth passwords come from var.synthetic_check_passwords, never from the YAML.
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
          }, {}))
        })
      })
    })
  }))
}
