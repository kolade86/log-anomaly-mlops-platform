#!/usr/bin/env bash
# The local part of tearing the platform down, after the terraform-apply workflow's
# destroy (which removes Argo CD's apps first, then the AWS layer). Run by you: it
# deletes AWS resources.
#
#   scripts/eks_down.sh [--yes]
#
# 1. refuse if the AWS layer's state still holds resources (run the destroy first);
# 2. destroy terraform/github-oidc (GitHub's OIDC provider and its two roles);
# 3. list anything still tagged project=log-anomaly, and count the instances left.
# Leaves the Terraform state bucket (docs/runbook-eks.md says how to delete it).
set -euo pipefail
cd "$(dirname "$0")/.."
START=$(date +%s)
. scripts/lib/eks.sh

APPROVE=()
[ "${1:-}" = "--yes" ] && APPROVE=(-auto-approve)
REGION=${AWS_REGION:-us-east-1}
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
STATE_BUCKET="log-anomaly-$ACCOUNT-tfstate"

step "1 the AWS layer's state"
# a state that can't be read is not an empty one: stop (bootstrap-backend.sh inits it)
left=$(terraform -chdir="$TF_DIR" state list) ||
  die "can't read the AWS layer's state: run terraform/bootstrap-backend.sh $REGION first"
[ -z "$left" ] || die "the AWS layer still holds $(grep -c . <<<"$left") resources: run the terraform-apply workflow with action=destroy first"
echo "empty"

step "2 GitHub OIDC trust (terraform/github-oidc)"
terraform -chdir=terraform/github-oidc destroy -input=false "${APPROVE[@]}" \
  -var "region=$REGION" \
  -var 'github={owner="unused", owner_id="0", repository="unused", repo_id="0"}'

step "3 what's left"
left=$(aws resourcegroupstaggingapi get-resources --tag-filters Key=project,Values=log-anomaly \
  --query 'ResourceTagMappingList[].ResourceARN' --output text | tr '\t' '\n' |
  grep -v ":::$STATE_BUCKET$" || true)
if [ -n "$left" ]; then
  echo "still tagged project=log-anomaly (the tag index can lag a few minutes):"
  # shellcheck disable=SC2001  # a regex, not a fixed string
  sed 's/[0-9]\{12\}/<account-id>/g' <<<"$left"
else
  echo "nothing tagged project=log-anomaly (except the state bucket)"
fi
n=$(aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped \
  --query 'length(Reservations[].Instances[])' --output text)
echo "instances (pending, running, stopping or stopped): $n"
echo "set the repository variable SANDBOX_ACTIVE to false"
step "done (the state bucket stays: docs/runbook-eks.md, \"Delete the state bucket\")"
