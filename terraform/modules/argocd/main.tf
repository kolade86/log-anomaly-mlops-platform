# The only things Terraform installs in the cluster: Argo CD and the root Application.
# Argo CD then installs everything else from Git (deploy/argocd/apps), with the facts
# below (registry, image tag, RDS, buckets, region, model version) as values.

resource "helm_release" "argocd" {
  name             = "argocd"
  namespace        = "argocd"
  create_namespace = true
  repository       = "https://argoproj.github.io/argo-helm"
  chart            = "argo-cd"
  version          = var.chart_version
  values           = [file(var.values_file)]
  wait             = true
  timeout          = 600
}

resource "helm_release" "root" {
  name      = "root"
  namespace = "argocd"
  chart     = var.root_chart
  values = [yamlencode({
    repoURL        = var.repo_url
    targetRevision = var.target_revision
    env            = "eks"
    facts          = var.facts
  })]
  depends_on = [helm_release.argocd] # the Application CRD
}
