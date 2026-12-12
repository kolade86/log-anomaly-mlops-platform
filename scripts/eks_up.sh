#!/usr/bin/env bash
# The local part of bringing the platform up in a new sandbox account. Run by you: it
# creates AWS resources (the state bucket, and GitHub's OIDC trust). Everything else is
# applied by GitHub workflows; docs/runbook-eks.md has the whole sequence.
#
#   scripts/eks_up.sh [--yes]   1 identity   the account, the identity, the region
#                               2 roles      count the account's IAM roles; recommend
#                                            app_role_mode
#                               3 instances  refuse if the account already has any
#                               4 backend    terraform/bootstrap-backend.sh
#                               5 oidc       terraform/github-oidc: GitHub's OIDC provider,
#                                            github-terraform and github-build
#                               6 next       the GitHub variables to set and the workflows
#                                            to run, in order
#   scripts/eks_up.sh data      after the platform is up: push the raw data (only) to
#                               the account's DVC bucket
#
# Region: AWS_REGION (default us-east-1). Each step stops at the first error.
set -euo pipefail
cd "$(dirname "$0")/.."
START=$(date +%s)
. scripts/lib/eks.sh

REGION=${AWS_REGION:-us-east-1}
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
APPROVE=()
MODE=up
case "${1:-}" in
  --yes) APPROVE=(-auto-approve) ;;
  data) MODE=data ;;
  "") ;;
  *) sed -n '2,20p' "$0"; exit 2 ;;
esac
case "$REGION" in us-east-1|us-west-2) ;; *) die "region $REGION: the sandbox allows us-east-1 and us-west-2";; esac

if [ "$MODE" = data ]; then
  step "data: the raw data to the account's DVC bucket"
  ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
  bucket="log-anomaly-$ACCOUNT-dvc"
  dvc remote add --local --force eks "s3://$bucket"
  dvc remote modify --local eks region "$REGION"
  # data/raw only: the pipeline makes everything else in the account (force_all)
  dvc push -r eks data/raw.dvc
  echo "pushed data/raw to s3://log-anomaly-<account-id>-dvc"
  echo "next: trigger log_anomaly_training with {\"git_ref\": \"main\", \"force_all\": true}"
  exit 0
fi

step "1 identity"
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
CALLER=$(aws sts get-caller-identity --query Arn --output text)
# an assumed role's session ARN -> the role's ARN (what an EKS access entry needs)
ME=$(sed -E 's#^arn:aws:sts::([0-9]+):assumed-role/([^/]+)/.*#arn:aws:iam::\1:role/\2#' <<<"$CALLER")
echo "account <account-id> (${#ACCOUNT} digits), region $REGION, identity ${ME/$ACCOUNT/<account-id>}"

step "2 roles"
# service-linked roles the platform's services create on first use
SLRS=(AWSServiceRoleForAmazonEKS AWSServiceRoleForAmazonEKSNodegroup AWSServiceRoleForAutoScaling AWSServiceRoleForRDS)
roles=$(aws iam list-roles --query 'Roles[].RoleName' --output text | tr '\t' '\n' | grep . || true)
ours=$(grep -c '^log-anomaly-' <<<"$roles" || true)
others=$(( $(grep -c . <<<"$roles" || true) - ours ))
missing=0
for r in "${SLRS[@]}"; do grep -qx "$r" <<<"$roles" || missing=$((missing + 1)); done
slr_now=$(grep -c '^AWSServiceRoleFor' <<<"$roles" || true)
echo "roles now: $others not ours ($slr_now service-linked), $ours ours"
echo "service-linked roles the platform will add: $missing"
recommend=""
for mode in per_app shared; do
  n=$([ "$mode" = per_app ] && echo 9 || echo 6)   # ours, the 2 GitHub roles included
  with=$(( others + missing + n )); without=$(( others - slr_now + n ))
  printf '  %-8s %d ours -> %2d in all if service-linked roles count, %2d if not\n' "$mode" "$n" "$with" "$without"
  if [ -z "$recommend" ] && [ "$with" -le 10 ]; then recommend=$mode; fi
done
if [ -z "$recommend" ]; then
  recommend=shared
  echo "WARNING: even shared exceeds 10 roles if service-linked roles count; check the account's roles first"
fi
echo "recommended app_role_mode: $recommend (assumes service-linked roles count: the safe reading)"

step "3 instances"
n=$(aws ec2 describe-instances --filters Name=instance-state-name,Values=pending,running,stopping,stopped \
  --query 'length(Reservations[].Instances[])' --output text)
[ "$n" = 0 ] || die "the account already has $n instance(s) in $REGION: the sandbox allows 9 in all, stopped ones included"
echo "none"

step "4 backend"
bash terraform/bootstrap-backend.sh "$REGION"

step "5 GitHub OIDC trust (terraform/github-oidc)"
origin=$(git remote get-url origin)
slug=$(sed -E 's#^(https://github.com/|git@github.com:)##; s#\.git$##' <<<"$origin")
[[ "$slug" =~ ^[^/]+/[^/]+$ ]] || die "origin isn't a GitHub repository: $origin"
# the numeric IDs, from GitHub's public API (the subject is ID-qualified)
ids=$(curl -fsS "https://api.github.com/repos/$slug" |
  python -c 'import json,sys; r=json.load(sys.stdin); print(r["owner"]["login"], r["owner"]["id"], r["name"], r["id"])') ||
  die "couldn't read https://api.github.com/repos/<owner>/<repo>"
read -r owner owner_id repo repo_id <<<"$ids"
terraform -chdir=terraform/github-oidc apply -input=false "${APPROVE[@]}" \
  -var "region=$REGION" \
  -var "github={owner=\"$owner\", owner_id=\"$owner_id\", repository=\"$repo\", repo_id=\"$repo_id\"}"

step "6 next: in GitHub, then the workflows"
cat <<MSG

Repository variables (Settings > Secrets and variables > Actions > Variables):
  AWS_ACCOUNT_ID   $ACCOUNT
  AWS_REGION       $REGION
  SANDBOX_ACTIVE   true
  APP_ROLE_MODE    $recommend
  EKS_ADMIN_ARNS   ["$ME"]        (you, for kubectl; the workflows' role is admin already)

Environments (Settings > Environments), if they don't exist yet:
  terraform-plan
  terraform-apply  required reviewer: you
  build

Then, in order (Actions tab, on main):
  1. terraform-apply  action=apply, confirm=apply: the AWS layer (ECR included).   (~20-25 min)
                      Argo CD is skipped this first time: the images aren't in ECR yet.
  2. images           Run workflow: builds, scans and pushes the 5 images to ECR    (~15-25 min)
  3. terraform-apply  action=apply again: Argo CD and the root Application          (~3-5 min)
  4. Argo CD syncs the platform; ESO copies the secrets from Secrets Manager        (~10-15 min)
     kubectl: aws eks update-kubeconfig --name log-anomaly --alias log-anomaly-eks
  5. locally: scripts/eks_up.sh data     (the raw data to S3)
  6. Airflow (scripts/eks_ports.sh): trigger log_anomaly_training with
     {"git_ref": "main", "force_all": true}
  7. promote the new version: with the MLflow port-forward up,
     MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/promote.py --version 1
     then pin it in a PR: deploy/charts/log-anomaly/values-eks.yaml, api.modelVersion

At the end of the session: terraform-apply with action=destroy, then scripts/eks_down.sh,
and set SANDBOX_ACTIVE to false.
MSG
step "done"
