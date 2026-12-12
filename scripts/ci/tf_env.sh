#!/usr/bin/env bash
# The terraform-plan workflow's set-up: initialise terraform/environments/sandbox against
# this account's state bucket, then export the inputs of the last local apply (the
# applied_inputs output) as TF_VAR_ values, so the plan shows what this pull request's
# code would change with your terraform.tfvars. Nothing is computed here: before the first
# apply there's no state, and the plan is skipped (APPLIED=false in $GITHUB_ENV).
# The account comes from repository variables (AWS_ACCOUNT_ID, AWS_REGION), never Git.
set -euo pipefail
cd "$(dirname "$0")/../.."
: "${AWS_ACCOUNT_ID:?set the repository variable AWS_ACCOUNT_ID}"
: "${AWS_REGION:?set the repository variable AWS_REGION}"
: "${GITHUB_ENV:?runs inside GitHub Actions}"
dir=terraform/environments/sandbox

terraform -chdir="$dir" init -input=false -lockfile=readonly \
  -backend-config="bucket=log-anomaly-${AWS_ACCOUNT_ID}-tfstate" \
  -backend-config="key=sandbox/terraform.tfstate" \
  -backend-config="region=$AWS_REGION" \
  -backend-config="encrypt=true" \
  -backend-config="use_lockfile=true"

if ! inputs=$(terraform -chdir="$dir" output -json applied_inputs 2>/dev/null) || [ "$inputs" = null ]; then
  echo "APPLIED=false" >> "$GITHUB_ENV"
  echo "no applied_inputs in the state yet: nothing to plan against"
  exit 0
fi
# one TF_VAR_<name>=<value> line per input: strings raw, the rest as JSON (Terraform
# parses both)
python3 - "$inputs" >> "$GITHUB_ENV" <<'PY'
import json, sys
for k, v in json.loads(sys.argv[1]).items():
    print(f"TF_VAR_{k}={v if isinstance(v, str) else json.dumps(v)}")
PY
echo "APPLIED=true" >> "$GITHUB_ENV"
echo "planning with the inputs of the last apply"
