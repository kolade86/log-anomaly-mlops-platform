# The trust between GitHub Actions and this account: GitHub's OIDC provider and two roles.
# Part of the dev root, applied locally with everything else.
#
#   github-terraform  trusted only by jobs in the terraform-plan and terraform-apply
#                     environments: the terraform-plan workflow's read-only plan (the
#                     deployer policy below, kept for an apply workflow), and cluster admin
#                     (an EKS access entry: the plan reads the Argo CD releases)
#   github-build      trusted only by jobs in the build environment: pushes our images
#                     to ECR, nothing else

data "aws_caller_identity" "current" {}
data "aws_partition" "current" {}

locals {
  account   = data.aws_caller_identity.current.account_id
  partition = data.aws_partition.current.partition
  subject   = "repo:${var.github.owner}@${var.github.owner_id}/${var.github.repository}@${var.github.repo_id}"
  issuer    = "token.actions.githubusercontent.com"
  trust = { for role, envs in {
    terraform = ["terraform-plan", "terraform-apply"]
    build     = ["build"]
    } : role => jsonencode({
      Version = "2012-10-17"
      Statement = [{
        Effect    = "Allow"
        Principal = { Federated = aws_iam_openid_connect_provider.github.arn }
        Action    = "sts:AssumeRoleWithWebIdentity"
        Condition = {
          StringEquals = {
            "${local.issuer}:aud" = "sts.amazonaws.com"
            "${local.issuer}:sub" = [for e in envs : "${local.subject}:environment:${e}"]
          }
        }
      }]
  }) }
}

resource "aws_iam_openid_connect_provider" "github" {
  url            = "https://${local.issuer}"
  client_id_list = ["sts.amazonaws.com"]
}

# --- github-terraform -----------------------------------------------------------------

resource "aws_iam_role" "terraform" {
  name                 = "${var.name}-github-terraform"
  assume_role_policy   = local.trust["terraform"]
  max_session_duration = 7200
}

# The deployer policy: what the AWS layer needs, no more than the sandbox's services.
# IAM is limited to roles named <name>-*, a fixed list of AWS-managed policies, and the
# service-linked roles EKS, Auto Scaling and RDS create, so this role can't make itself
# (or anything else) an administrator.
resource "aws_iam_role_policy" "terraform" {
  name = "deployer"
  role = aws_iam_role.terraform.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Sid      = "Infrastructure"
        Effect   = "Allow"
        Action   = ["ec2:*", "eks:*", "rds:*", "ecr:*", "autoscaling:Describe*", "tag:GetResources", "sts:GetCallerIdentity"]
        Resource = "*"
      },
      {
        Sid      = "OurBuckets" # the platform's buckets and the Terraform state
        Effect   = "Allow"
        Action   = "s3:*"
        Resource = ["arn:${local.partition}:s3:::${var.name}-${local.account}-*"]
      },
      {
        Sid      = "ListBuckets"
        Effect   = "Allow"
        Action   = ["s3:ListAllMyBuckets", "s3:GetBucketLocation"]
        Resource = "*"
      },
      {
        Sid    = "OurSecrets" # ours, and the RDS master user's (created by RDS for us)
        Effect = "Allow"
        Action = "secretsmanager:*"
        Resource = [
          "arn:${local.partition}:secretsmanager:${var.region}:${local.account}:secret:${var.name}/*",
          "arn:${local.partition}:secretsmanager:${var.region}:${local.account}:secret:rds!*",
        ]
      },
      {
        Sid      = "OurTopics" # the alerts topic and its subscriptions
        Effect   = "Allow"
        Action   = "sns:*"
        Resource = "arn:${local.partition}:sns:${var.region}:${local.account}:${var.name}-*"
      },
      {
        Sid      = "ListSecrets"
        Effect   = "Allow"
        Action   = ["secretsmanager:ListSecrets"]
        Resource = "*"
      },
      {
        Sid      = "AwsManagedKeys" # the default keys of RDS, Secrets Manager and EBS
        Effect   = "Allow"
        Action   = ["kms:DescribeKey", "kms:ListAliases", "kms:CreateGrant", "kms:Decrypt", "kms:Encrypt", "kms:GenerateDataKey*"]
        Resource = "*"
      },
      {
        Sid    = "OurRoles"
        Effect = "Allow"
        Action = [
          "iam:CreateRole", "iam:DeleteRole", "iam:GetRole", "iam:UpdateRole", "iam:UpdateAssumeRolePolicy",
          "iam:TagRole", "iam:UntagRole", "iam:ListRoleTags", "iam:ListRolePolicies",
          "iam:ListAttachedRolePolicies", "iam:ListInstanceProfilesForRole",
          "iam:PutRolePolicy", "iam:GetRolePolicy", "iam:DeleteRolePolicy", "iam:PassRole",
        ]
        Resource = "arn:${local.partition}:iam::${local.account}:role/${var.name}-*"
      },
      {
        Sid      = "AttachOnlyTheseManagedPolicies"
        Effect   = "Allow"
        Action   = ["iam:AttachRolePolicy", "iam:DetachRolePolicy"]
        Resource = "arn:${local.partition}:iam::${local.account}:role/${var.name}-*"
        Condition = {
          ArnEquals = {
            "iam:PolicyARN" = [for p in [
              "AmazonEKSClusterPolicy", "AmazonEKSWorkerNodePolicy", "AmazonEKS_CNI_Policy",
              "AmazonEC2ContainerRegistryPullOnly",
            ] : "arn:${local.partition}:iam::aws:policy/${p}"]
          }
        }
      },
      {
        Sid      = "ReadIam"
        Effect   = "Allow"
        Action   = ["iam:GetPolicy", "iam:GetPolicyVersion", "iam:ListPolicies", "iam:ListRoles", "iam:GetOpenIDConnectProvider", "iam:ListOpenIDConnectProviders"]
        Resource = "*"
      },
      {
        Sid      = "ServiceLinkedRoles"
        Effect   = "Allow"
        Action   = "iam:CreateServiceLinkedRole"
        Resource = "*"
        Condition = {
          StringEquals = {
            "iam:AWSServiceName" = [
              "eks.amazonaws.com", "eks-nodegroup.amazonaws.com", "autoscaling.amazonaws.com", "rds.amazonaws.com",
            ]
          }
        }
      },
    ]
  })
}

# --- github-build ---------------------------------------------------------------------

resource "aws_iam_role" "build" {
  name               = "${var.name}-github-build"
  assume_role_policy = local.trust["build"]
}

resource "aws_iam_role_policy" "build" {
  name = "ecr-push"
  role = aws_iam_role.build.id
  policy = jsonencode({
    Version = "2012-10-17"
    Statement = [
      {
        Effect   = "Allow"
        Action   = "ecr:GetAuthorizationToken"
        Resource = "*" # account-wide by design
      },
      {
        Effect = "Allow"
        Action = [
          "ecr:BatchCheckLayerAvailability", "ecr:BatchGetImage", "ecr:CompleteLayerUpload",
          "ecr:DescribeImages", "ecr:GetDownloadUrlForLayer", "ecr:InitiateLayerUpload",
          "ecr:ListImages", "ecr:PutImage", "ecr:UploadLayerPart",
        ]
        Resource = "arn:${local.partition}:ecr:${var.region}:${local.account}:repository/${var.name}/*"
      },
    ]
  })
}
