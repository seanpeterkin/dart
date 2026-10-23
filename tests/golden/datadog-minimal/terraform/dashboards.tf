locals {
  # key => YAML file under ../dashboards
  dashboards = {
    minimal = "minimal.yaml"
  }
}

resource "dash0_dashboard" "migrated" {
  for_each       = local.dashboards
  dashboard_yaml = file("${path.module}/../dashboards/${each.value}")
}
