# Credentials come from the environment (or a dash0 CLI profile):
#   export DASH0_API_URL=https://api.<region>.aws.dash0.com
#   export DASH0_AUTH_TOKEN=auth_...
provider "dash0" {
  dataset = var.dataset
}
