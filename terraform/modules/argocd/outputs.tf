output "root_values" {
  description = "What the root Application was given (no secrets in it)."
  value       = helm_release.root.values
}
