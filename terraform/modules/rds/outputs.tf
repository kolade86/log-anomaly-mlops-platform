output "endpoint" {
  description = "The host name (no port)."
  value       = aws_db_instance.this.address
}

output "master_secret_arn" {
  description = "Secrets Manager: the master user's name and password (managed by RDS)."
  value       = aws_db_instance.this.master_user_secret[0].secret_arn
}

output "engine_version" {
  value = aws_db_instance.this.engine_version_actual
}
