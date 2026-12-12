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
