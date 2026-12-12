#!/usr/bin/env bash
# The terraform workflows' shared set-up (plan and apply): exports the backend settings
# and the TF_VAR_ values to $GITHUB_ENV, and initialises the sandbox root against this
# account's state bucket. Everything account-specific comes from repository variables
# (AWS_ACCOUNT_ID, AWS_REGION, ...), never from Git.
#
#   scripts/ci/tf_env.sh <target-revision>
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${AWS_ACCOUNT_ID:?set the repository variable AWS_ACCOUNT_ID}"
: "${AWS_REGION:?set the repository variable AWS_REGION}"
: "${GITHUB_ENV:?runs inside GitHub Actions}"
target_revision=${1:?target revision}

tag=$(bash scripts/image_tag.sh)
cluster_exists=false
clusters=$(aws eks list-clusters --region "$AWS_REGION" --query clusters --output text)
if grep -qx log-anomaly <<<"$(tr '\t' '\n' <<<"$clusters")"; then
  cluster_exists=true
fi
{
  echo "TF_VAR_region=$AWS_REGION"
  echo "TF_VAR_repo_url=https://github.com/${GITHUB_REPOSITORY}.git"
  echo "TF_VAR_target_revision=$target_revision"
  echo "TF_VAR_image_tag=$tag"
  echo "TF_VAR_app_role_mode=${APP_ROLE_MODE:-shared}"
  echo "TF_VAR_eks_admin_principal_arns=${EKS_ADMIN_ARNS:-[]}"
  if [ -n "${EKS_PUBLIC_ACCESS_CIDRS:-}" ]; then
    echo "TF_VAR_eks_public_access_cidrs=$EKS_PUBLIC_ACCESS_CIDRS"
  fi
  echo "IMAGE_TAG=$tag"
  echo "CLUSTER_EXISTS=$cluster_exists"
} >> "$GITHUB_ENV"
echo "image tag $tag, cluster exists: $cluster_exists, target revision $target_revision"

terraform -chdir=terraform/environments/sandbox init -input=false -lockfile=readonly \
  -backend-config="bucket=log-anomaly-${AWS_ACCOUNT_ID}-tfstate" \
  -backend-config="key=sandbox/terraform.tfstate" \
  -backend-config="region=$AWS_REGION" \
  -backend-config="encrypt=true" \
  -backend-config="use_lockfile=true"
