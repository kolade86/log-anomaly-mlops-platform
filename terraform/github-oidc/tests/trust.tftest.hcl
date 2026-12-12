# Offline (mocked AWS): each role is trusted by its environments only, with GitHub's
# ID-qualified subjects.

mock_provider "aws" {
  mock_data "aws_caller_identity" {
    defaults = { account_id = "123456789012" }
  }
  mock_data "aws_partition" {
    defaults = { partition = "aws" }
  }
  mock_resource "aws_iam_openid_connect_provider" {
    defaults = { arn = "arn:aws:iam::123456789012:oidc-provider/token.actions.githubusercontent.com" }
  }
}

variables {
  github = { owner = "o", owner_id = "11", repository = "r", repo_id = "22" }
}

run "subjects_are_id_qualified_and_per_environment" {
  command = apply # mocked: nothing leaves this machine
  assert {
    condition = jsondecode(aws_iam_role.terraform.assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == [
      "repo:o@11/r@22:environment:terraform-plan",
      "repo:o@11/r@22:environment:terraform-apply",
    ]
    error_message = "github-terraform: the terraform-plan and terraform-apply environments only."
  }
  assert {
    condition = jsondecode(aws_iam_role.build.assume_role_policy).Statement[0].Condition.StringEquals["token.actions.githubusercontent.com:sub"] == [
      "repo:o@11/r@22:environment:build",
    ]
    error_message = "github-build: the build environment only."
  }
}

run "refuses_names_instead_of_ids" {
  command = plan
  variables { github = { owner = "o", owner_id = "o", repository = "r", repo_id = "r" } }
  expect_failures = [var.github]
}
