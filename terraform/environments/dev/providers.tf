provider "aws" {
  region = var.region
  default_tags {
    tags = local.tags
  }
}

# Talks to the cluster only for the cluster module (install_argocd = true): with a token
# from `aws eks get-token`, as the identity that applies (its access entry is admin).
provider "helm" {
  kubernetes = {
    host                   = module.eks.endpoint
    cluster_ca_certificate = base64decode(module.eks.certificate_authority)
    exec = {
      api_version = "client.authentication.k8s.io/v1beta1"
      command     = "aws"
      args        = ["eks", "get-token", "--cluster-name", module.eks.cluster_name, "--region", var.region]
    }
  }
}
