output "names" {
  description = "The secrets' names (no values: those are never in state)."
  value       = sort([for s in aws_secretsmanager_secret.this : s.name])
}
