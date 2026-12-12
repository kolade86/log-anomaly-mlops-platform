#!/usr/bin/env bash
# Tear the platform down, in the order that leaves nothing behind. Run by you: it deletes
# AWS resources.
#
#   scripts/eks_down.sh [--yes]
#
# 1. delete the Argo CD Applications and wait until Argo CD has removed what they deployed
#    (pods using RDS, any load balancer), while Argo CD still runs;
# 2. terraform destroy (terraform/environments/dev: everything, GitHub's OIDC trust
#    included; buckets and repositories are emptied first, force_destroy);
# 3. list anything still tagged project=log-anomaly, and count the instances left.
# Leaves the Terraform state bucket (docs/runbook-eks.md says how to delete it).
set -euo pipefail
cd "$(dirname "$0")/.."
START=$(date +%s)
. scripts/lib/eks.sh

APPROVE=()
[ "${1:-}" = "--yes" ] && APPROVE=(-auto-approve)
REGION=$(tf_out region 2>/dev/null || echo "${AWS_REGION:-us-east-1}")
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
STATE_BUCKET="log-anomaly-$ACCOUNT-tfstate"

step "1 the Argo CD Applications"
clusters=$(aws eks list-clusters --query clusters --output text)
if grep -qx log-anomaly <<<"$(tr '\t' '\n' <<<"$clusters")"; then
  find_kubectl
  aws eks update-kubeconfig --name log-anomaly --region "$REGION" --alias "$CONTEXT" >/dev/null
  if [ -n "$(kubectl -n argocd get applications.argoproj.io --no-headers 2>/dev/null)" ]; then
    kubectl -n argocd delete applications.argoproj.io --all --wait=false
    waited=0
    until [ -z "$(kubectl -n argocd get applications.argoproj.io --no-headers 2>/dev/null)" ]; do
      if [ "$waited" -ge 900 ]; then
        echo "Applications still there after 15 min (destroying anyway):"
        kubectl -n argocd get applications.argoproj.io || true
        break
      fi
      sleep 15; waited=$((waited + 15))
    done
    echo "Applications gone after ${waited} s"
  else
    echo "no Applications"
  fi
else
  echo "no cluster"
fi

step "2 terraform destroy"
terraform -chdir="$TF_DIR" destroy -input=false "${APPROVE[@]}"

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
echo "delete the repository variable AWS_ACCOUNT_ID (the AWS jobs then skip)"
step "done (the state bucket stays: docs/runbook-eks.md, \"Delete the state bucket\")"
