# Offline checks of the sandbox's limits (terraform test, mocked providers: no AWS call,
# no credentials). Each run plans with one bad value and expects its validation to fail.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012", arn = "arn:aws:iam::123456789012:user/example" }
  }
  mock_data "aws_iam_session_context" {
    defaults = { issuer_arn = "arn:aws:iam::123456789012:user/example" }
  }
  mock_data "aws_availability_zones" {
    defaults = { names = ["us-east-1a", "us-east-1b"] }
  }
  mock_data "aws_region" {
    defaults = { region = "us-east-1" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_data "aws_eks_addon_version" {
    defaults = { version = "v1.0.0-eksbuild.1" }
  }
  mock_resource "aws_ecr_repository" {
    defaults = { repository_url = "123456789012.dkr.ecr.us-east-1.amazonaws.com/log-anomaly/x" }
  }
  mock_resource "aws_eks_cluster" {
    defaults = {
      endpoint              = "https://example.eks.amazonaws.com"
      certificate_authority = [{ data = "Y2E=" }]
      vpc_config            = [{ cluster_security_group_id = "sg-12345678" }]
    }
  }
  mock_resource "aws_db_instance" {
    defaults = { master_user_secret = [{ secret_arn = "arn:aws:secretsmanager:us-east-1:123456789012:secret:x" }] }
  }
  mock_resource "aws_iam_role" {
    defaults = { arn = "arn:aws:iam::123456789012:role/x" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
  mock_resource "aws_s3_bucket" {
    defaults = { arn = "arn:aws:s3:::x" }
  }
}

mock_provider "helm" {}

# every input the root takes, so a local terraform.tfvars (which terraform test also
# reads) can't change the outcome
variables {
  install_argocd           = false
  github                   = { owner = "o", owner_id = "11", repository = "r", repo_id = "22" }
  eks_admin_principal_arns = []
  app_role_mode            = "shared"
  region                   = "us-east-1"
  repo_url                 = ""
  target_revision          = "main"
  image_tag                = ""
}

run "defaults_are_within_the_sandbox" {
  command = plan
  assert {
    condition     = output.iam_role_count == 6
    error_message = "shared: 6 roles (cluster, node, eso, platform, and the 2 GitHub roles)."
  }
  assert {
    condition     = output.expected_node_allocatable_memory_mib == 3165
    error_message = "t3.medium with maxPods 30: ~3,165 Mi allocatable."
  }
}

run "per_app_roles_nine" {
  command = plan
  variables { app_role_mode = "per_app" }
  assert {
    condition     = output.iam_role_count == 9
    error_message = "per_app: 9 roles (cluster, node, eso, mlflow, pipeline, api, monitor, and the 2 GitHub roles)."
  }
}

run "refuses_an_unknown_role_mode" {
  command = plan
  variables { app_role_mode = "one_each" }
  expect_failures = [var.app_role_mode]
}

run "refuses_another_region" {
  command = plan
  variables { region = "eu-west-1" }
  expect_failures = [var.region]
}

run "refuses_a_large_instance" {
  command = plan
  variables { node_instance_type = "t3.large" }
  expect_failures = [var.node_instance_type]
}

run "refuses_arm_instances" {
  command = plan
  variables { node_instance_type = "t4g.medium" }
  expect_failures = [var.node_instance_type]
}

run "refuses_more_than_9_nodes" {
  command = plan
  variables { platform_node_count = 9 }
  expect_failures = [var.platform_node_count]
}

run "refuses_a_large_db" {
  command = plan
  variables { rds_instance_class = "db.m5.large" }
  expect_failures = [var.rds_instance_class]
}

run "refuses_more_than_50_gb_of_rds" {
  command = plan
  variables { rds_storage_gb = 100 }
  expect_failures = [var.rds_storage_gb]
}

run "refuses_large_volumes" {
  command = plan
  variables { node_volume_gb = 200 }
  expect_failures = [var.node_volume_gb]
}

run "refuses_a_malformed_cidr" {
  command = plan
  variables { eks_public_access_cidrs = ["10.0.0.0"] }
  expect_failures = [var.eks_public_access_cidrs]
}

run "argocd_needs_an_image_tag" {
  command = plan
  variables {
    install_argocd = true
    repo_url       = "https://example.invalid/repo.git"
  }
  expect_failures = [var.image_tag]
}

run "argocd_install_plans" {
  command = plan
  variables {
    install_argocd = true
    repo_url       = "https://example.invalid/repo.git"
    image_tag      = "0123456789ab"
  }
  assert {
    condition     = length(module.argocd) == 1
    error_message = "install_argocd: the argocd module is planned."
  }
}

run "no_admins_listed_makes_the_applier_the_admin" {
  command = plan
  assert {
    condition     = length(output.applied_inputs.eks_admin_principal_arns) == 1 && output.applied_inputs.eks_admin_principal_arns[0] == "arn:aws:iam::123456789012:user/example"
    error_message = "With eks_admin_principal_arns empty, the identity running the apply is the admin."
  }
}

run "listed_admins_replace_the_default" {
  command = plan
  variables { eks_admin_principal_arns = ["arn:aws:iam::123456789012:role/team", "arn:aws:iam::123456789012:user/example"] }
  assert {
    condition     = length(output.applied_inputs.eks_admin_principal_arns) == 2
    error_message = "The listed admins are used as given."
  }
}

run "refuses_a_session_arn_as_admin" {
  command = plan
  variables { eks_admin_principal_arns = ["arn:aws:sts::123456789012:assumed-role/admin/me"] }
  expect_failures = [var.eks_admin_principal_arns]
}

run "refuses_github_names_instead_of_ids" {
  command = plan
  variables { github = { owner = "o", owner_id = "o", repository = "r", repo_id = "r" } }
  expect_failures = [var.github]
}
