# The dev environment (in the Pluralsight sandbox): one account, one cluster, one root. Applied by
# you, locally (docs/runbook-eks.md), in two steps: install_argocd = false (the whole AWS
# layer, GitHub's OIDC trust and ECR included), then, once the images workflow has pushed
# the images, install_argocd = true (the cluster layer: Argo CD, the add-ons and the
# Applications; module "cluster"). Everything is tagged project=log-anomaly.

locals {
  name           = "log-anomaly"
  tags           = { project = "log-anomaly", environment = "dev", managed-by = "terraform" }
  secrets_prefix = "${local.name}/"
  secret_store   = "aws-secrets-manager" # ESO's ClusterSecretStore (platform-base)
  # two zones EKS supports (by ID: zone names differ per account); not use1-az3
  az_ids = {
    us-east-1 = ["use1-az1", "use1-az2"]
    us-west-2 = ["usw2-az1", "usw2-az2"]
  }
  repo_root = "${path.module}/../../.."

  # EKS Pod Identity: which role each service account gets. per_app: its own role;
  # shared: the one platform role. The Airflow API server reads task logs, with the
  # pipeline's role.
  app_of = {
    "mlflow/mlflow"              = "mlflow"
    "airflow/airflow-worker"     = "pipeline" # task pods: DVC, task logs
    "airflow/airflow-api-server" = "pipeline" # reads task logs
    "log-anomaly/api"            = "api"      # prediction capture
    "log-anomaly/monitor"        = "monitor"  # capture, training features, labels
  }
  # Alertmanager publishes to SNS with the shared role (per_app: the monitor's, which
  # already handles alerts): no role of its own
  alerts_role = var.app_role_mode == "shared" ? "platform" : "monitor"
  pod_identities = merge(
    { for sa, app in local.app_of : sa => module.iam.app_role_arns[var.app_role_mode == "shared" ? "platform" : app] },
    { "monitoring/kube-prometheus-stack-alertmanager" = module.iam.app_role_arns[local.alerts_role] },
    { "external-secrets/external-secrets" = module.iam.eso_role_arn },
    # stage 16 (enable_alb): the AWS Load Balancer Controller
    { for sa, arn in { "kube-system/aws-load-balancer-controller" = module.iam.lb_controller_role_arn } : sa => arn if var.enable_alb },
  )
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

# The identity running the apply, as an IAM ARN: an assumed-role session becomes its
# role's ARN, a user stays a user ARN. The account comes only from the credentials.
data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
}

locals {
  # cluster admins: eks_admin_principal_arns, or (when empty) whoever applies
  eks_admins = length(var.eks_admin_principal_arns) > 0 ? var.eks_admin_principal_arns : [data.aws_iam_session_context.current.issuer_arn]
}

# GitHub's OIDC provider and the two roles the workflows assume (terraform-plan's
# github-terraform, images' github-build)
module "github_oidc" {
  source = "../../modules/github-oidc"
  name   = local.name
  region = var.region
  github = var.github
}

module "network" {
  source       = "../../modules/network"
  name         = local.name
  az_ids       = local.az_ids[var.region]
  cluster_name = local.name
}

module "storage" {
  source = "../../modules/storage"
  name   = local.name
}

module "ecr" {
  source       = "../../modules/ecr"
  repositories = [for i in ["api", "monitor", "mlflow", "airflow", "pipeline"] : "${local.name}/${i}"]
}

module "secrets" {
  source = "../../modules/secrets"
  prefix = local.secrets_prefix
}

module "iam" {
  source             = "../../modules/iam"
  name               = local.name
  app_role_mode      = var.app_role_mode
  buckets            = module.storage.bucket_arns
  lb_controller      = var.enable_alb
  secrets_arn_prefix = "arn:${data.aws_partition.current.partition}:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${local.secrets_prefix}"
}

# Alertmanager -> SNS -> email (alert_email); no new role: the app role may publish
module "alerts" {
  source = "../../modules/alerts"
  name   = "${local.name}-alerts"
  email  = var.alert_email
}

resource "aws_iam_role_policy" "alerts_publish" {
  name = "alerts-publish"
  role = module.iam.app_role_names[local.alerts_role]
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = "sns:Publish"
      Resource = module.alerts.topic_arn
    }]
  })
}

module "eks" {
  source             = "../../modules/eks"
  name               = local.name
  kubernetes_version = var.kubernetes_version
  subnet_ids         = module.network.public_subnet_ids
  # you (local.eks_admins: by default the identity that applies, which needs it to
  # install Argo CD), and github-terraform (the plan workflow reads the Argo CD
  # releases; its ARN from known parts: a for_each key must be known when planning)
  admin_principal_arns = toset(concat(local.eks_admins, [
    "arn:${data.aws_partition.current.partition}:iam::${data.aws_caller_identity.current.account_id}:role/${module.github_oidc.terraform_role_name}",
  ]))
  public_access_cidrs = var.eks_public_access_cidrs
  cluster_role_arn    = module.iam.cluster_role_arn
  node_role_arn       = module.iam.node_role_arn
  pod_identities      = local.pod_identities
  max_pods            = var.max_pods
  root_volume_gb      = var.node_volume_gb
  addon_versions      = var.addon_versions
  instance_tags       = local.tags
  node_groups = {
    platform = {
      size          = var.platform_node_count
      instance_type = var.node_instance_type
      labels        = { pool = "platform" }
    }
    training = {
      size          = var.training_node_count
      instance_type = var.node_instance_type
      labels        = { pool = "training" }
      taints        = [{ key = "pool", value = "training", effect = "NO_SCHEDULE" }]
    }
  }
}

module "rds" {
  source                   = "../../modules/rds"
  name                     = local.name
  vpc_id                   = module.network.vpc_id
  subnet_ids               = module.network.private_subnet_ids
  client_security_group_id = module.eks.cluster_security_group_id
  engine_version           = var.rds_engine_version
  instance_class           = var.rds_instance_class
  allocated_storage_gb     = var.rds_storage_gb
}

# ESO may also read the RDS master user's secret (named by RDS), for the db-setup Job
resource "aws_iam_role_policy" "eso_rds_master" {
  name = "rds-master-secret"
  role = module.iam.eso_role_name
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = module.rds.master_secret_arn
    }]
  })
}

# The cluster layer (install_argocd = true): Argo CD, ESO, platform-base, the add-ons and
# the Applications. Argo CD deploys what CI builds; everything else is installed here.
module "cluster" {
  source          = "../../modules/cluster"
  count           = var.install_argocd ? 1 : 0
  deploy_dir      = "${local.repo_root}/deploy"
  repo_url        = var.repo_url
  target_revision = var.target_revision
  # Alertmanager's SNS receiver (kube-prometheus-stack's eks values)
  alerting = {
    snsTopicArn = module.alerts.topic_arn
    region      = var.region
  }
  # stage 16 (enable_alb): the AWS Load Balancer Controller; null: not installed
  load_balancer_controller = var.enable_alb ? {
    clusterName = module.eks.cluster_name
    region      = var.region
    vpcId       = module.network.vpc_id
  } : null
  platform_values = {
    external = { postgres = { externalName = module.rds.endpoint } }
    externalSecrets = {
      store  = local.secret_store
      region = var.region
      prefix = local.secrets_prefix
    }
  }
  # only what Git can't know; never the image tag (Git: values-eks.yaml). With enable_alb
  # (stage 16) also `alb`: the canary then routes by ALB weights, open only to admin_cidrs.
  facts = merge({
    region          = var.region
    ecrRegistry     = module.ecr.registry
    secretStore     = local.secret_store
    secretsPrefix   = local.secrets_prefix
    rdsMasterSecret = module.rds.master_secret_arn # db-setup's ExternalSecret (named by RDS)
    buckets = {
      dvc         = module.storage.bucket_names["dvc"]
      mlflow      = module.storage.bucket_names["mlflow"]
      capture     = module.storage.bucket_names["capture"]
      airflowLogs = module.storage.bucket_names["airflow-logs"]
    }
  }, { for k, v in { alb = { inboundCidrs = var.admin_cidrs } } : k => v if var.enable_alb })
  depends_on = [module.eks, module.secrets, aws_iam_role_policy.eso_rds_master, aws_iam_role_policy.alerts_publish]
}

# Argo CD's release keeps its place in the state (it was module.argocd)
moved {
  from = module.argocd
  to   = module.cluster
}

# The identity that applies needs cluster admin to install the cluster layer (no creator admin:
# bootstrap_cluster_creator_admin_permissions = false). Only possible to miss when
# eks_admin_principal_arns is set without it. A warning, not an error: the first apply
# doesn't need it.
check "the_applier_is_a_cluster_admin" {
  assert {
    condition     = contains(local.eks_admins, data.aws_iam_session_context.current.issuer_arn)
    error_message = "The identity applying isn't in eks_admin_principal_arns: it can't install the cluster layer (install_argocd = true) or use kubectl. Leave the list empty to make it the admin."
  }
}
