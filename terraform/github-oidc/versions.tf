terraform {
  required_version = "~> 1.16.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0"
    }
  }

  # the same state bucket as environments/sandbox, its own key (backend.hcl, written by
  # bootstrap-backend.sh)
  backend "s3" {}
}

provider "aws" {
  region = var.region
  default_tags {
    tags = { project = "log-anomaly", environment = "sandbox", managed-by = "terraform", root = "github-oidc" }
  }
}
