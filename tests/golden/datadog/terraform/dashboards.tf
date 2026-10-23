locals {
  # key => YAML file under ../dashboards
  dashboards = {
    checkout_service_overview = "checkout-service-overview.yaml"
    edge_hosts_free_layout    = "edge-hosts-free-layout.yaml"
  }
}

resource "dash0_dashboard" "migrated" {
  for_each       = local.dashboards
  dashboard_yaml = file("${path.module}/../dashboards/${each.value}")
}
