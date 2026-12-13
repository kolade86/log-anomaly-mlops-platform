# The role ARNs wait for their policies: EKS must not use a role before it can act.

output "cluster_role_arn" {
  value      = aws_iam_role.cluster.arn
  depends_on = [aws_iam_role_policy_attachment.cluster]
}

output "node_role_arn" {
  value      = aws_iam_role.node.arn
  depends_on = [aws_iam_role_policy_attachment.node]
}

output "eso_role_arn" {
  value      = aws_iam_role.eso.arn
  depends_on = [aws_iam_role_policy.eso]
}

output "eso_role_name" {
  value = aws_iam_role.eso.name
}

output "lb_controller_role_arn" {
  description = "The AWS Load Balancer Controller's role (null unless lb_controller)."
  value       = one(aws_iam_role.lb_controller[*].arn)
  depends_on  = [aws_iam_role_policy.lb_controller]
}

output "app_role_arns" {
  description = "App role ARN by app (shared: platform; per_app: mlflow, pipeline, api, monitor)."
  value       = { for k, r in aws_iam_role.app : k => r.arn }
  depends_on  = [aws_iam_role_policy.app]
}

output "app_role_names" {
  description = "App role name by app (as app_role_arns)."
  value       = { for k, r in aws_iam_role.app : k => r.name }
}

output "role_count" {
  description = "Roles this module creates."
  value       = 3 + length(aws_iam_role.lb_controller) + length(aws_iam_role.app)
}
