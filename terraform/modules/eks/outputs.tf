output "cluster_name" {
  value = aws_eks_cluster.this.name
}

output "endpoint" {
  value = aws_eks_cluster.this.endpoint
}

output "certificate_authority" {
  value = aws_eks_cluster.this.certificate_authority[0].data
}

output "cluster_security_group_id" {
  description = "EKS's cluster security group: the managed nodes have it."
  value       = aws_eks_cluster.this.vpc_config[0].cluster_security_group_id
}

output "addon_versions" {
  value = local.addon_version
}

output "pod_identity_service_accounts" {
  description = "The service accounts (namespace/name) with a Pod Identity association."
  value       = sort(keys(aws_eks_pod_identity_association.this))
}
