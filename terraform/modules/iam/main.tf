# The roles of the AWS layer (the GitHub roles live in modules/github-oidc):
#   cluster, node, eso                      always
#   lb-controller                           lb_controller = true (stage 16: the ALB)
#   platform                                app_role_mode = "shared"
#   mlflow, pipeline, api, monitor          app_role_mode = "per_app"
# Pods get AWS access only through EKS Pod Identity (no IAM users, no access keys; the
# nodes' IMDS is closed to pods by a hop limit of 1).

data "aws_partition" "current" {}
data "aws_caller_identity" "current" {}

locals {
  managed = "arn:${data.aws_partition.current.partition}:iam::aws:policy"
  b       = var.buckets
  # what each app may do, per bucket: rw (read, write, delete), r (read), w (write only)
  app_access = {
    mlflow   = { (local.b["mlflow"]) = "rw" }                                # artifacts
    pipeline = { (local.b["dvc"]) = "rw", (local.b["airflow-logs"]) = "rw" } # DVC, task logs
    api      = { (local.b["capture"]) = "w" }                                # prediction capture
    monitor  = { (local.b["capture"]) = "r", (local.b["dvc"]) = "r" }        # capture, references
  }
  shared_access = {
    for arn in distinct(flatten([for a in values(local.app_access) : keys(a)])) :
    arn => "rw"
  }
  app_roles = var.app_role_mode == "shared" ? { platform = local.shared_access } : local.app_access
  actions = {
    r  = ["s3:GetObject"]
    w  = ["s3:PutObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
    rw = ["s3:GetObject", "s3:PutObject", "s3:DeleteObject", "s3:AbortMultipartUpload", "s3:ListMultipartUploadParts"]
  }
  pod_identity_trust = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "pods.eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
      Condition = { StringEquals = { "aws:SourceAccount" = data.aws_caller_identity.current.account_id } }
    }]
  })
}

# --- cluster --------------------------------------------------------------------------

resource "aws_iam_role" "cluster" {
  name = "${var.name}-cluster"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "eks.amazonaws.com" }
      Action    = ["sts:AssumeRole", "sts:TagSession"]
    }]
  })
}

resource "aws_iam_role_policy_attachment" "cluster" {
  role       = aws_iam_role.cluster.name
  policy_arn = "${local.managed}/AmazonEKSClusterPolicy"
}

# --- nodes ----------------------------------------------------------------------------

resource "aws_iam_role" "node" {
  name = "${var.name}-node"
  assume_role_policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect    = "Allow"
      Principal = { Service = "ec2.amazonaws.com" }
      Action    = "sts:AssumeRole"
    }]
  })
}

resource "aws_iam_role_policy_attachment" "node" {
  for_each = toset([
    "AmazonEKSWorkerNodePolicy",
    "AmazonEKS_CNI_Policy", # the VPC CNI runs with the node's role (no extra role)
    "AmazonEC2ContainerRegistryPullOnly",
  ])
  role       = aws_iam_role.node.name
  policy_arn = "${local.managed}/${each.value}"
}

# --- External Secrets Operator: read this project's secrets ---------------------------

resource "aws_iam_role" "eso" {
  name               = "${var.name}-eso"
  assume_role_policy = local.pod_identity_trust
}

resource "aws_iam_role_policy" "eso" {
  name = "project-secrets"
  role = aws_iam_role.eso.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [{
      Effect   = "Allow"
      Action   = ["secretsmanager:GetSecretValue", "secretsmanager:DescribeSecret"]
      Resource = "${var.secrets_arn_prefix}*"
    }]
  })
  # the RDS master user's secret (named by RDS, rds!db-...): aws_iam_role_policy.eso_rds
  # in the environment, once RDS exists
}

# --- AWS Load Balancer Controller (lb_controller): the API's ALB (stage 16) -----------
# Its published policy, verbatim (policies/: the controller's docs/install/iam_policy.json
# at the version pinned in deploy/addons.yaml). It is broad by design (it creates and
# tags load balancers, target groups and security groups); its tag conditions limit
# deletes to what it created.

resource "aws_iam_role" "lb_controller" {
  count              = var.lb_controller ? 1 : 0
  name               = "${var.name}-lb-controller"
  assume_role_policy = local.pod_identity_trust
}

resource "aws_iam_role_policy" "lb_controller" {
  count  = var.lb_controller ? 1 : 0
  name   = "aws-load-balancer-controller"
  role   = aws_iam_role.lb_controller[0].id
  policy = file("${path.module}/policies/aws-load-balancer-controller.json")
}

# --- the apps (EKS Pod Identity) ------------------------------------------------------

resource "aws_iam_role" "app" {
  for_each           = local.app_roles
  name               = "${var.name}-${each.key}"
  assume_role_policy = local.pod_identity_trust
}

resource "aws_iam_role_policy" "app" {
  for_each = local.app_roles
  name     = "buckets"
  role     = aws_iam_role.app[each.key].id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = concat(
      [{
        Sid      = "List"
        Effect   = "Allow"
        Action   = ["s3:ListBucket", "s3:GetBucketLocation"]
        Resource = keys(each.value)
      }],
      [for arn, access in each.value : {
        Effect   = "Allow"
        Action   = local.actions[access]
        Resource = "${arn}/*"
      }],
    )
  })
}
