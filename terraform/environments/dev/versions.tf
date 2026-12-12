terraform {
  required_version = "~> 1.16.0"

  required_providers {
    aws = {
      source  = "hashicorp/aws"
      version = "6.75.0"
    }
    helm = {
      source  = "hashicorp/helm"
      version = "3.3.0"
    }
    random = {
      source  = "hashicorp/random"
      version = "3.9.1"
    }
  }

  # bucket, key, region and use_lockfile: backend.hcl, written by bootstrap-backend.sh
  # (gitignored: the bucket name holds the account ID)
  backend "s3" {}
}
