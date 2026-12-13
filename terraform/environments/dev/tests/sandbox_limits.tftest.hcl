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
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:123456789012:log-anomaly-alerts" }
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
  alert_email              = ""
}

run "defaults_are_within_the_sandbox" {
  command = plan
  assert {
    condition     = output.iam_role_count == 6
    error_message = "shared: 6 roles (cluster, node, eso, platform, and the 2 GitHub roles); no ALB by default."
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

run "the_cluster_layer_needs_a_repo_url" {
  command = plan
  variables {
    install_argocd = true
  }
  expect_failures = [var.repo_url]
}

# --- stage 16 (optional): enable_alb, the AWS Load Balancer Controller ------------------

run "the_alb_needs_admin_cidrs" {
  command = plan
  variables {
    install_argocd = true
    enable_alb     = true
    repo_url       = "https://example.invalid/repo.git"
  }
  expect_failures = [var.admin_cidrs]
}

run "the_alb_adds_the_controller_its_role_and_the_facts" {
  command = plan
  variables {
    install_argocd = true
    enable_alb     = true
    repo_url       = "https://example.invalid/repo.git"
    admin_cidrs    = ["203.0.113.10/32"]
  }
  assert {
    condition     = output.iam_role_count == 7
    error_message = "enable_alb, shared: 7 roles (the controller's added)."
  }
  assert {
    condition     = join(",", module.cluster[0].fact_names) == "alb,buckets,ecrRegistry,rdsMasterSecret,region,secretStore,secretsPrefix"
    error_message = "enable_alb: the Applications get alb (the ALB's inbound CIDRs)."
  }
  assert {
    condition     = contains(keys(module.cluster[0].addon_versions), "aws-load-balancer-controller")
    error_message = "enable_alb: the controller is installed."
  }
  assert {
    condition     = contains(module.eks.pod_identity_service_accounts, "kube-system/aws-load-balancer-controller")
    error_message = "enable_alb: the controller's role through Pod Identity."
  }
}

run "the_alb_per_app_fills_the_limit" {
  command = plan
  variables {
    enable_alb    = true
    app_role_mode = "per_app"
  }
  assert {
    condition     = output.iam_role_count == 10
    error_message = "enable_alb, per_app: 10 roles, the sandbox's whole limit."
  }
}

run "refuses_an_alb_open_to_everyone" {
  command = plan
  variables { admin_cidrs = ["203.0.113.10/32", "0.0.0.0/0"] }
  expect_failures = [var.admin_cidrs]
}

run "refuses_a_malformed_admin_cidr" {
  command = plan
  variables { admin_cidrs = ["203.0.113.10"] }
  expect_failures = [var.admin_cidrs]
}

run "the_cluster_layer_plans_without_an_image_tag" {
  command = plan
  variables {
    install_argocd = true
    repo_url       = "https://example.invalid/repo.git"
  }
  assert {
    condition     = length(module.cluster) == 1
    error_message = "install_argocd: the cluster module is planned."
  }
  assert {
    condition     = join(",", module.cluster[0].fact_names) == "buckets,ecrRegistry,rdsMasterSecret,region,secretStore,secretsPrefix"
    error_message = "The Applications get only what Git can't know from Terraform; never an image tag (it's in Git)."
  }
  assert {
    condition     = join(",", keys(module.cluster[0].addon_versions)) == "argo-rollouts,argocd,external-secrets,kube-prometheus-stack"
    error_message = "EKS: Argo CD, Argo Rollouts, ESO and kube-prometheus-stack (metrics-server is an EKS add-on; the ALB controller only with enable_alb)."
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

# --- alerts: Alertmanager -> SNS -> email, with no role of its own ---------------------

run "no_alert_email_no_subscription" {
  command = plan
  assert {
    condition     = !output.alerts_email_subscribed
    error_message = "alert_email empty: the topic only, no subscription."
  }
  assert {
    condition     = module.alerts.topic_name == "log-anomaly-alerts"
    error_message = "The topic is log-anomaly-alerts."
  }
}

run "alert_email_subscribes_without_a_new_role" {
  command = plan
  variables { alert_email = "someone@example.invalid" }
  assert {
    condition     = output.alerts_email_subscribed
    error_message = "alert_email set: one email subscription."
  }
  assert {
    condition     = output.iam_role_count == 6
    error_message = "Alerts add no IAM role: still 6 (shared)."
  }
  assert {
    condition     = aws_iam_role_policy.alerts_publish.role == "log-anomaly-platform"
    error_message = "The shared app role may publish to the topic (sns:Publish only: infra_tests/terraform)."
  }
  assert {
    condition     = contains(module.eks.pod_identity_service_accounts, "monitoring/kube-prometheus-stack-alertmanager")
    error_message = "Alertmanager's service account gets the app role through Pod Identity."
  }
}

run "per_app_alerts_use_the_monitor_role" {
  command = plan
  variables { app_role_mode = "per_app" }
  assert {
    condition     = output.iam_role_count == 9 && aws_iam_role_policy.alerts_publish.role == "log-anomaly-monitor"
    error_message = "per_app: still 9 roles; Alertmanager publishes with the monitor's role."
  }
}

run "refuses_a_malformed_alert_email" {
  command = plan
  variables { alert_email = "not-an-address" }
  expect_failures = [var.alert_email]
}
