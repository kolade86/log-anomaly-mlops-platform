output "registry" {
  description = "The registry address: <account-id>.dkr.ecr.<region>.amazonaws.com."
  value       = split("/", values(aws_ecr_repository.this)[0].repository_url)[0]
}

output "repository_arns" {
  value = [for r in aws_ecr_repository.this : r.arn]
}
