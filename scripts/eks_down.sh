#!/usr/bin/env bash
# Tear the platform down, in the order that leaves nothing behind. Run by you: it deletes
# AWS resources.
#
#   scripts/eks_down.sh [--yes]
#
# 1. the API's ALB, if there is one (stage 16, enable_alb; otherwise "no Ingress"): stop
#    Argo CD syncing the log-anomaly Application (or it would put the
#    Ingress back), delete the Ingress while the AWS Load Balancer Controller still runs
#    (its finalizer waits until the ALB, its target groups and security groups are
#    deleted), and check the ALB is gone (its network interfaces would block deleting
#    the VPC);
# 2. delete the Argo CD Applications and wait until Argo CD has removed what they deployed
#    (pods using RDS), while Argo CD still runs;
# 3. terraform destroy (terraform/environments/dev: everything, GitHub's OIDC trust
#    included; buckets and repositories are emptied first, force_destroy);
# 4. list anything still tagged project=log-anomaly, and count the instances left.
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

step "1 the API's ALB"
clusters=$(aws eks list-clusters --query clusters --output text)
if grep -qx log-anomaly <<<"$(tr '\t' '\n' <<<"$clusters")"; then
  find_kubectl
  aws eks update-kubeconfig --name log-anomaly --region "$REGION" --alias "$CONTEXT" >/dev/null
  if kubectl -n log-anomaly get ingress api >/dev/null 2>&1; then
    alb=$(kubectl -n log-anomaly get ingress api \
      -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')
    kubectl -n argocd patch applications.argoproj.io log-anomaly --type merge \
      -p '{"spec":{"syncPolicy":null}}' >/dev/null 2>&1 || true
    kubectl -n log-anomaly delete ingress api --timeout=10m
    if [ -n "$alb" ]; then
      waited=0
      while [ -n "$(aws elbv2 describe-load-balancers \
          --query "LoadBalancers[?DNSName=='$alb'].LoadBalancerArn" --output text)" ]; do
        if [ "$waited" -ge 300 ]; then
          echo "the ALB $alb is still there after 5 min: delete it (EC2 > Load balancers)," >&2
          echo "then run this again (terraform destroy can't delete the VPC while it exists)" >&2
          exit 1
        fi
        sleep 15; waited=$((waited + 15))
      done
    fi
    echo "Ingress and ALB gone"
  else
    echo "no Ingress"
  fi
else
  echo "no cluster"
fi

step "2 the Argo CD Applications"
if grep -qx log-anomaly <<<"$(tr '\t' '\n' <<<"$clusters")"; then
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

step "3 terraform destroy"
terraform -chdir="$TF_DIR" destroy -input=false "${APPROVE[@]}"

step "4 what's left"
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
