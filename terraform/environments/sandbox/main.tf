# The sandbox environment: one account, one cluster. Applied by the terraform-apply
# workflow (as the github-terraform role from terraform/github-oidc). Everything is tagged
# project=log-anomaly.

locals {
  name           = "log-anomaly"
  tags           = { project = "log-anomaly", environment = "sandbox", managed-by = "terraform" }
  secrets_prefix = "${local.name}/"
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
  pod_identities = merge(
    { for sa, app in local.app_of : sa => module.iam.app_role_arns[var.app_role_mode == "shared" ? "platform" : app] },
    { "external-secrets/external-secrets" = module.iam.eso_role_arn },
  )
}

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

data "aws_iam_session_context" "current" {
  arn = data.aws_caller_identity.current.arn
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
  secrets_arn_prefix = "arn:${data.aws_partition.current.partition}:secretsmanager:${var.region}:${data.aws_caller_identity.current.account_id}:secret:${local.secrets_prefix}"
}

module "eks" {
  source             = "../../modules/eks"
  name               = local.name
  kubernetes_version = var.kubernetes_version
  subnet_ids         = module.network.public_subnet_ids
  # the identity that applies (the github-terraform role) and any listed
  admin_principal_arns = toset(concat([data.aws_iam_session_context.current.issuer_arn], var.eks_admin_principal_arns))
  public_access_cidrs  = var.eks_public_access_cidrs
  cluster_role_arn     = module.iam.cluster_role_arn
  node_role_arn        = module.iam.node_role_arn
  pod_identities       = local.pod_identities
  max_pods             = var.max_pods
  root_volume_gb       = var.node_volume_gb
  addon_versions       = merge(var.addon_versions, var.metrics_server_addon ? {} : { metrics-server = null })
  instance_tags        = local.tags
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

module "argocd" {
  source          = "../../modules/argocd"
  count           = var.install_argocd ? 1 : 0
  chart_version   = var.argocd_chart_version
  values_file     = "${local.repo_root}/deploy/argocd/values.yaml"
  root_chart      = "${local.repo_root}/deploy/argocd/root"
  repo_url        = var.repo_url
  target_revision = var.target_revision
  facts = {
    region      = var.region
    ecrRegistry = module.ecr.registry
    imageTag    = var.image_tag
    rdsEndpoint = module.rds.endpoint
    # ESO reads it (the rds-master ExternalSecret); the others have fixed names under
    # secretsPrefix
    rdsMasterSecretArn = module.rds.master_secret_arn
    secretsPrefix      = local.secrets_prefix
    buckets = {
      dvc         = module.storage.bucket_names["dvc"]
      mlflow      = module.storage.bucket_names["mlflow"]
      capture     = module.storage.bucket_names["capture"]
      airflowLogs = module.storage.bucket_names["airflow-logs"]
    }
    metricsServerAddon = var.metrics_server_addon
  }
  depends_on = [module.eks, module.secrets, aws_iam_role_policy.eso_rds_master]
}
