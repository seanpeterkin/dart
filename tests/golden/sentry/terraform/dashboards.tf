locals {
  # key => YAML file under ../dashboards
  dashboards = {
    backend_overview   = "backend-overview.yaml"
    logs_and_leftovers = "logs-and-leftovers.yaml"
    my_services        = "my-services.yaml"
  }
}

resource "dash0_dashboard" "migrated" {
  for_each       = local.dashboards
  dashboard_yaml = file("${path.module}/../dashboards/${each.value}")
}
