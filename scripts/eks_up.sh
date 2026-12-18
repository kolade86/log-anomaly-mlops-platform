#!/usr/bin/env bash
# The first local step in a new sandbox account: check the identity and the region, and
# create the Terraform state bucket (terraform/bootstrap-backend.sh: it writes to AWS, so
# you run it). Nothing else: you apply terraform/environments/dev yourself, as the
# printed next steps (and docs/runbook-eks.md) say.
#
#   scripts/eks_up.sh          identity, region, state bucket, next steps
#   scripts/eks_up.sh data     after the platform is up: push the raw data (only) to the
#                              account's DVC bucket
#
# Region: AWS_REGION (default us-east-1). Stops at the first error.
set -euo pipefail
cd "$(dirname "$0")/.."
START=$(date +%s)
. scripts/lib/eks.sh

REGION=${AWS_REGION:-us-east-1}
export AWS_REGION=$REGION AWS_DEFAULT_REGION=$REGION
MODE=up
case "${1:-}" in
  data) MODE=data ;;
  "") ;;
  *) sed -n '2,11p' "$0"; exit 2 ;;
esac
case "$REGION" in us-east-1|us-west-2) ;; *) die "region $REGION: the sandbox allows us-east-1 and us-west-2";; esac

if [ "$MODE" = data ]; then
  step "data: the raw data to the account's DVC bucket"
  ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
  bucket="log-anomaly-$ACCOUNT-dvc"
  dvc remote add --local --force eks "s3://$bucket"
  dvc remote modify --local eks region "$REGION"
  # the tracked data only (data/raw, and data/ct, the published CT slice): the pipeline
  # makes everything else in the account (its stages run because their outputs aren't
  # in the bucket yet)
  dvc push -r eks data/raw.dvc data/ct.dvc
  echo "pushed data/raw and data/ct to s3://log-anomaly-<account-id>-dvc"
  echo "next: trigger log_anomaly_training with {\"git_ref\": \"main\"}"
  exit 0
fi

step "1 identity and region"
CALLER=$(aws sts get-caller-identity --query Arn --output text)
# the kind of identity only: the account and the names stay off the screen
kind=$(sed -E 's#^arn:aws:(sts|iam)::[0-9]+:([a-z-]+)/.*#\2#' <<<"$CALLER")
echo "signed in (${kind}), region $REGION"

step "2 state bucket (terraform/bootstrap-backend.sh)"
bash terraform/bootstrap-backend.sh "$REGION"

step "3 next"
cat <<MSG

1. terraform/environments/dev/terraform.tfvars (from terraform.tfvars.example):
     region          = "$REGION"
     github          = { ... }   the numeric IDs: https://api.github.com/repos/<owner>/<repo>
     alert_email     = "..."     where alerts are mailed (only in this gitignored file)
     install_argocd  = false
     repo_url        = "https://github.com/<owner>/<repo>.git"
   No account ID or ARN: the account comes from your credentials, and whoever applies
   becomes the cluster admin (eks_admin_principal_arns only to add others).

2. First apply (the AWS layer, GitHub's OIDC trust, ECR and the alerts topic; ~20 min):
     terraform -chdir=terraform/environments/dev apply

3. Confirm the alerts subscription: click the link in the mail AWS sends to alert_email.

4. GitHub (Settings > Secrets and variables > Actions > Variables):
     AWS_ACCOUNT_ID = the output of: aws sts get-caller-identity --query Account --output text
     AWS_REGION     = $REGION
   (AWS_ACCOUNT_ID being set is what turns the AWS steps on.)
   and an environment named "build" (Settings > Environments), if it doesn't exist.

5. Actions > images > Run workflow (on main): builds, checks, scans, pushes and signs the
   images, then commits their tag to the EKS values files on main (~4 min with a warm
   cache). Then: git pull.

6. Second apply: in terraform.tfvars set install_argocd = true, then:
     terraform -chdir=terraform/environments/dev apply
   (~10-15 min: Argo CD, ESO, platform-base, kube-prometheus-stack, Argo Rollouts and
   the Applications; Argo CD then syncs log-anomaly, mlflow and airflow in ~5-10 min)

7. scripts/eks_ports.sh (Argo CD and every UI), scripts/eks_up.sh data, then train
   ({"git_ref": "main"}), promote and pin: docs/runbook-eks.md.
MSG
step "done"
