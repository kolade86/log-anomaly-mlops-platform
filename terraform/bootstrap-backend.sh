#!/usr/bin/env bash
# Create this account's Terraform state bucket (once per account), write backend.hcl for
# both roots and run terraform init in each. Run by you, never by an assistant: it writes
# to AWS. scripts/eks_up.sh runs it.
#
#   terraform/bootstrap-backend.sh [region]      (default: AWS_REGION, else us-east-1)
#
# The bucket: log-anomaly-<account-id>-tfstate, versioned, encrypted (SSE-S3), public
# access blocked, tagged project=log-anomaly. Locking: S3 lock files (use_lockfile), so
# no DynamoDB table. One bucket, one key per root:
#   github-oidc/terraform.tfstate   terraform/github-oidc (applied locally, once)
#   sandbox/terraform.tfstate       terraform/environments/sandbox (the workflows)
# backend.hcl is gitignored (the bucket name holds the account ID); the workflows pass
# the same settings on the command line.
# Safe to re-run. scripts/eks_down.sh leaves this bucket; it says how to delete it.
set -euo pipefail
cd "$(dirname "$0")"

REGION=${1:-${AWS_REGION:-us-east-1}}
case "$REGION" in us-east-1|us-west-2) ;; *) echo "region $REGION: the sandbox allows us-east-1 and us-west-2" >&2; exit 1;; esac
START=$(date +%s)

ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
BUCKET="log-anomaly-${ACCOUNT}-tfstate"

if [ -n "$(aws s3api list-buckets --query "Buckets[?Name=='$BUCKET'].Name" --output text)" ]; then
  echo "state bucket exists: log-anomaly-<account-id>-tfstate"
else
  if [ "$REGION" = us-east-1 ]; then
    aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" >/dev/null
  else
    aws s3api create-bucket --bucket "$BUCKET" --region "$REGION" \
      --create-bucket-configuration "LocationConstraint=$REGION" >/dev/null
  fi
  echo "created state bucket log-anomaly-<account-id>-tfstate"
fi
aws s3api put-bucket-versioning --bucket "$BUCKET" --versioning-configuration Status=Enabled
aws s3api put-bucket-encryption --bucket "$BUCKET" --server-side-encryption-configuration \
  '{"Rules":[{"ApplyServerSideEncryptionByDefault":{"SSEAlgorithm":"AES256"}}]}'
aws s3api put-public-access-block --bucket "$BUCKET" --public-access-block-configuration \
  BlockPublicAcls=true,IgnorePublicAcls=true,BlockPublicPolicy=true,RestrictPublicBuckets=true
aws s3api put-bucket-tagging --bucket "$BUCKET" \
  --tagging 'TagSet=[{Key=project,Value=log-anomaly},{Key=purpose,Value=terraform-state}]'

for root in github-oidc:github-oidc environments/sandbox:sandbox; do
  dir=${root%%:*} key=${root##*:}
  cat > "$dir/backend.hcl" <<HCL
bucket       = "$BUCKET"
key          = "$key/terraform.tfstate"
region       = "$REGION"
encrypt      = true
use_lockfile = true
HCL
  echo "wrote $dir/backend.hcl"
  terraform -chdir="$dir" init -input=false -reconfigure -backend-config=backend.hcl >/dev/null
  echo "terraform init: $dir"
done
echo "bootstrap-backend: done in $(( $(date +%s) - START )) s"
