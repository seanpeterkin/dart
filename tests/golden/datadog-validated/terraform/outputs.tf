output "dashboard_urls" {
  value = { for k, d in dash0_dashboard.migrated : k => d.url }
}

output "check_rule_urls" {
  value = { for k, r in dash0_check_rule.migrated : k => r.url }
}

output "synthetic_check_urls" {
  value = { for k, s in dash0_synthetic_check.migrated : k => s.url }
}
