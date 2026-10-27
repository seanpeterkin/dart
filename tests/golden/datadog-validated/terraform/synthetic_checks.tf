locals {
  # key => YAML file under ../synthetic-checks and the notification channels it routes to
  synthetic_checks = {
    checkout_api_health   = { file = "checkout-api-health.yaml", channels = ["slack_ops_alerts"], basic_auth = true, secret_headers = [], live = false }
    orders_api_with_token = { file = "orders-api-with-token.yaml", channels = [], basic_auth = false, secret_headers = ["Authorization"], live = false }
    status_page           = { file = "status-page.yaml", channels = [], basic_auth = false, secret_headers = [], live = true }
    search_api            = { file = "search-api.yaml", channels = [], basic_auth = false, secret_headers = [], live = true }
    inventory_api         = { file = "inventory-api.yaml", channels = [], basic_auth = false, secret_headers = [], live = true }
    pricing_api           = { file = "pricing-api.yaml", channels = [], basic_auth = false, secret_headers = [], live = true }
    internal_admin_health = { file = "internal-admin-health.yaml", channels = [], basic_auth = false, secret_headers = [], live = false }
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

  # A check that needs a basic-auth password or credential headers is enabled only once they are set.
  # Whether a secret is set is not itself secret, so `plan` still shows each check's YAML.
  synthetic_check_enabled = {
    for k, v in local.synthetic_checks : k => (
      v.basic_auth || length(v.secret_headers) > 0
      ? v.live && (!v.basic_auth || nonsensitive(lookup(var.synthetic_check_passwords, k, "") != "")) && alltrue([
        for h in v.secret_headers : nonsensitive(lookup(lookup(var.synthetic_check_headers, k, {}), h, "") != "")
      ])
      : local.synthetic_check_docs[k].spec.enabled
    )
  }
}

resource "dash0_synthetic_check" "migrated" {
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
