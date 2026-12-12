#!/usr/bin/env bash
# Exit 0 if every image is in ECR at the tag, 1 (listing the missing ones) if not.
# Read-only (ecr:DescribeImages).   scripts/ci/images_present.sh <tag>
set -euo pipefail
cd "$(dirname "$0")/../.."
tag=${1:?tag}
missing=()
for name in $(bash scripts/image_tag.sh --images); do
  if ! aws ecr describe-images --repository-name "log-anomaly/$name" \
      --image-ids "imageTag=$tag" >/dev/null 2>&1; then
    missing+=("log-anomaly/$name:$tag")
  fi
done
if [ ${#missing[@]} -gt 0 ]; then
  printf 'not in ECR: %s\n' "${missing[@]}"
  exit 1
fi
echo "all images in ECR at $tag"
