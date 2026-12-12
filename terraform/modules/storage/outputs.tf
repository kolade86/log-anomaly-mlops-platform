output "bucket_names" {
  description = "Bucket name by key (dvc, mlflow, capture, airflow-logs)."
  value       = { for k, b in aws_s3_bucket.this : k => b.bucket }
}

output "bucket_arns" {
  description = "Bucket ARN by key."
  value       = { for k, b in aws_s3_bucket.this : k => b.arn }
}
