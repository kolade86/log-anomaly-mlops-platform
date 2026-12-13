# Read by the scripts (terraform output -raw <name>). They name the account: print them,
# never commit them.

output "cluster_name" {
  value = module.eks.cluster_name
}

output "region" {
  value = var.region
}

output "ecr_registry" {
  value = module.ecr.registry
}

output "rds_endpoint" {
  value = module.rds.endpoint
}

output "rds_master_secret_arn" {
  value = module.rds.master_secret_arn
}

output "rds_engine_version" {
  value = module.rds.engine_version
}

output "bucket_names" {
  value = module.storage.bucket_names
}

output "alerts_topic_arn" {
  description = "Alertmanager publishes here (SNS); alert_email gets it by mail once confirmed."
  value       = module.alerts.topic_arn
}

output "alerts_email_subscribed" {
  description = "Whether an email subscription exists: confirm it from the mail AWS sends."
  value       = module.alerts.email_subscribed
}

output "addon_versions" {
  description = "The add-on versions installed (pin the defaulted ones in addon_versions)."
  value       = module.eks.addon_versions
}

output "secret_names" {
  description = "The platform's secrets in Secrets Manager (names only: values never reach state)."
  value       = module.secrets.names
}

output "iam_role_count" {
  description = "IAM roles of this project (the GitHub roles included). The sandbox allows 10 in all, service-linked roles included if they count."
  value       = module.iam.role_count + module.github_oidc.role_count
  precondition {
    condition     = module.iam.role_count + module.github_oidc.role_count <= 10
    error_message = "More than 10 IAM roles: the sandbox's limit."
  }
}

output "expected_node_allocatable_memory_mib" {
  description = "t3.medium: capacity ~3,851 Mi - (255 Mi + 11 Mi x maxPods) - 100 Mi eviction."
  value       = floor((3943368 - (255 + 11 * var.max_pods + 100) * 1024) / 1024)
}

output "cluster_addon_versions" {
  description = "The cluster's add-on charts (deploy/addons.yaml), once installed."
  value       = var.install_argocd ? module.cluster[0].addon_versions : {}
}

output "kubernetes_version" {
  value = var.kubernetes_version
}

output "repo_url" {
  value = var.repo_url
}

output "github_build_role_arn" {
  description = "The images workflow assumes it (built from the AWS_ACCOUNT_ID repository variable)."
  value       = module.github_oidc.build_role_arn
}

output "github_terraform_role_arn" {
  description = "The terraform-plan workflow assumes it."
  value       = module.github_oidc.terraform_role_arn
}

# The terraform-plan workflow plans the pull request's code with the inputs of the last
# local apply, read from here: it computes none of its own.
output "applied_inputs" {
  description = "The variables of the last apply, for the terraform-plan and terraform-apply workflows (sensitive: alert_email; scripts/ci/tf_env.sh masks it in the logs)."
  sensitive   = true
  value = {
    region                   = var.region
    github                   = var.github
    app_role_mode            = var.app_role_mode
    eks_admin_principal_arns = local.eks_admins # resolved: the plan runs as another identity
    eks_public_access_cidrs  = var.eks_public_access_cidrs
    enable_alb               = var.enable_alb
    admin_cidrs              = var.admin_cidrs
    install_argocd           = var.install_argocd
    repo_url                 = var.repo_url
    target_revision          = var.target_revision
    alert_email              = var.alert_email
  }
}
