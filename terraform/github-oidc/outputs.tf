output "terraform_role_arn" {
  description = "github-terraform: the terraform-plan and terraform-apply workflows assume it."
  value       = aws_iam_role.terraform.arn
}

output "build_role_arn" {
  description = "github-build: the images workflow assumes it to push to ECR."
  value       = aws_iam_role.build.arn
}

output "role_count" {
  value = 2
}
