output "terraform_role_arn" {
  description = "github-terraform: the terraform-plan workflow assumes it."
  value       = aws_iam_role.terraform.arn
}

output "build_role_arn" {
  description = "github-build: the images workflow assumes it to push to ECR."
  value       = aws_iam_role.build.arn
}

output "role_count" {
  description = "IAM roles this module creates."
  value       = 2
}

output "terraform_role_name" {
  description = "Known at plan time (unlike the ARN), so it can key an EKS access entry."
  value       = aws_iam_role.terraform.name
}
