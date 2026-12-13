# Everything Terraform installs in the cluster: the rule is that Argo CD deploys what CI
# builds (the Applications), and the bootstrap installs everything else. In order:
# Argo CD, External Secrets Operator, platform-base (the namespaces, priority classes,
# external services and the ClusterSecretStore), kube-prometheus-stack, Argo Rollouts and
# (stage 16, when load_balancer_controller is set) the AWS Load Balancer Controller, then
# the Applications. The same charts and values as scripts/kind_up.sh on kind; the
# add-ons are pinned once, in deploy/addons.yaml.

locals {
  addons = yamldecode(file("${var.deploy_dir}/addons.yaml"))
  # each add-on's values: values.yaml, then eks.yaml if there is one
  addon_values = { for name, _ in local.addons : name => [
    for f in ["values.yaml", "eks.yaml"] : file("${var.deploy_dir}/values/${name}/${f}")
    if fileexists("${var.deploy_dir}/values/${name}/${f}")
  ] }
}

resource "helm_release" "argocd" {
  name             = "argocd"
  namespace        = local.addons["argocd"].namespace
  create_namespace = true
  repository       = local.addons["argocd"].repo
  chart            = local.addons["argocd"].chart
  version          = local.addons["argocd"].version
  values           = local.addon_values["argocd"]
  wait             = true
  timeout          = 600
}

resource "helm_release" "external_secrets" {
  name             = "external-secrets"
  namespace        = local.addons["external-secrets"].namespace
  create_namespace = true
  repository       = local.addons["external-secrets"].repo
  chart            = local.addons["external-secrets"].chart
  version          = local.addons["external-secrets"].version
  values           = local.addon_values["external-secrets"]
  wait             = true
  timeout          = 600
}

# needs ESO's CRDs (the ClusterSecretStore, Grafana's ExternalSecret)
resource "helm_release" "platform_base" {
  name      = "platform-base"
  namespace = "kube-system" # the release record only: its objects name their namespaces
  chart     = "${var.deploy_dir}/charts/platform-base"
  values = [
    file("${var.deploy_dir}/charts/platform-base/values-eks.yaml"),
    yamlencode(var.platform_values),
  ]
  wait       = true
  depends_on = [helm_release.external_secrets]
}

# into the monitoring namespace (platform-base), with Grafana's admin Secret (ESO)
resource "helm_release" "kube_prometheus_stack" {
  name       = "kube-prometheus-stack"
  namespace  = local.addons["kube-prometheus-stack"].namespace
  repository = local.addons["kube-prometheus-stack"].repo
  chart      = local.addons["kube-prometheus-stack"].chart
  version    = local.addons["kube-prometheus-stack"].version
  # the add-on's values, then the SNS topic (eks.yaml's Alertmanager receiver)
  values     = concat(local.addon_values["kube-prometheus-stack"], [yamlencode({ alerting = var.alerting })])
  wait       = true
  timeout    = 900
  depends_on = [helm_release.platform_base]
}

resource "helm_release" "argo_rollouts" {
  name             = "argo-rollouts"
  namespace        = local.addons["argo-rollouts"].namespace
  create_namespace = true
  repository       = local.addons["argo-rollouts"].repo
  chart            = local.addons["argo-rollouts"].chart
  version          = local.addons["argo-rollouts"].version
  values           = local.addon_values["argo-rollouts"]
  wait             = true
}

# Stage 16 (optional): the API's ALB (its Ingress, canary.trafficRouting: alb). Only when
# load_balancer_controller is set (enable_alb). Its role comes through Pod Identity
# (kube-system/aws-load-balancer-controller); the cluster, region and VPC are given, as
# the pods can't reach IMDS.
resource "helm_release" "aws_load_balancer_controller" {
  count      = var.load_balancer_controller == null ? 0 : 1
  name       = "aws-load-balancer-controller"
  namespace  = local.addons["aws-load-balancer-controller"].namespace
  repository = local.addons["aws-load-balancer-controller"].repo
  chart      = local.addons["aws-load-balancer-controller"].chart
  version    = local.addons["aws-load-balancer-controller"].version
  values     = concat(local.addon_values["aws-load-balancer-controller"], [yamlencode(var.load_balancer_controller)])
  wait       = true
  timeout    = 600
}

# The Applications: what Argo CD deploys from Git. Their charts use the CRDs above
# (ExternalSecret, ServiceMonitor, PrometheusRule) and the namespaces of platform-base.
resource "helm_release" "applications" {
  name      = "applications"
  namespace = local.addons["argocd"].namespace
  chart     = "${var.deploy_dir}/argocd/applications"
  values = [yamlencode({
    repoURL        = var.repo_url
    targetRevision = var.target_revision
    env            = "eks"
    facts          = var.facts
  })]
  depends_on = [
    helm_release.argocd,
    helm_release.platform_base,
    helm_release.kube_prometheus_stack,
    helm_release.argo_rollouts,
    # destroyed after the Applications: it deletes the ALB when the Ingress goes
    helm_release.aws_load_balancer_controller,
  ]
}
