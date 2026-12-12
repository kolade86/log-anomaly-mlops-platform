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

output "addon_versions" {
  description = "The add-on versions installed (pin the defaulted ones in addon_versions)."
  value       = module.eks.addon_versions
}

output "secret_names" {
  description = "The platform's secrets in Secrets Manager (names only: values never reach state)."
  value       = module.secrets.names
}

output "iam_role_count" {
  description = "IAM roles of this project: this root's, plus terraform/github-oidc's 2. The sandbox allows 10 in all, service-linked roles included if they count."
  value       = module.iam.role_count + 2
  precondition {
    condition     = module.iam.role_count + 2 <= 10
    error_message = "More than 10 IAM roles: the sandbox's limit."
  }
}

output "expected_node_allocatable_memory_mib" {
  description = "t3.medium: capacity ~3,851 Mi - (255 Mi + 11 Mi x maxPods) - 100 Mi eviction."
  value       = floor((3943368 - (255 + 11 * var.max_pods + 100) * 1024) / 1024)
}

output "kubernetes_version" {
  value = var.kubernetes_version
}

output "repo_url" {
  value = var.repo_url
}
