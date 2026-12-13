output "applications_values" {
  description = "What the Applications were given (no secrets in it)."
  value       = helm_release.applications.values
}

output "addon_versions" {
  description = "The add-on charts installed, by name (deploy/addons.yaml)."
  value = { for name, a in local.addons : name => a.version if contains(a.envs, "eks") && (
    name != "aws-load-balancer-controller" || var.load_balancer_controller != null
  ) }
}

output "fact_names" {
  description = "The names of what the Applications get from Terraform."
  value       = sort(keys(var.facts))
}
