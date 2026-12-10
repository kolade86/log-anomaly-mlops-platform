#!/usr/bin/env bash
# Create the DVC bucket in the local object store. Safe to run again: an
# existing bucket is left as it is.
#
#   scripts/create_bucket.sh          creates the bucket "dvc"
#   scripts/create_bucket.sh <name>   creates another bucket
set -euo pipefail
cd "$(dirname "$0")/.."

BUCKET="${1:-dvc}"
weed_shell() { echo "$1" | docker compose exec -T objectstore weed shell 2>/dev/null; }

if weed_shell "s3.bucket.list" | grep -Eq "^[[:space:]]*${BUCKET}([[:space:]]|$)"; then
  echo "bucket ${BUCKET} already exists"
else
  weed_shell "s3.bucket.create -name ${BUCKET}"
  weed_shell "s3.bucket.list" | grep -Eq "^[[:space:]]*${BUCKET}([[:space:]]|$)" \
    || { echo "bucket ${BUCKET} was not created" >&2; exit 1; }
  echo "bucket ${BUCKET} created"
fi
