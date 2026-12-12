#!/usr/bin/env bash
# Create the project's buckets in the local object store: "dvc" (DVC remote),
# "mlflow" (MLflow artifacts) and "capture" (the API's prediction capture).
# Safe to run again: an existing bucket is left as it is.
#
#   scripts/create_bucket.sh                creates dvc, mlflow and capture
#   scripts/create_bucket.sh <name> ...     creates the named buckets
set -euo pipefail
cd "$(dirname "$0")/.."

weed_shell() { echo "$1" | docker compose exec -T objectstore weed shell 2>/dev/null; }
exists() { grep -Eq "^[[:space:]]*$1([[:space:]]|$)" <<<"$(weed_shell "s3.bucket.list")"; }

[ "$#" -gt 0 ] || set -- dvc mlflow capture
for BUCKET in "$@"; do
  if exists "$BUCKET"; then
    echo "bucket ${BUCKET} already exists"
  else
    weed_shell "s3.bucket.create -name ${BUCKET}" >/dev/null
    exists "$BUCKET" || { echo "bucket ${BUCKET} was not created" >&2; exit 1; }
    echo "bucket ${BUCKET} created"
  fi
done
