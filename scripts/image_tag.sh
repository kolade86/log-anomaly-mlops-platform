#!/usr/bin/env bash
# Print our images' tag: the last commit that changed an image input (12 hex digits).
# One rule for every place that needs it: scripts/kind_images.sh (kind), the images
# workflow (ECR) and the terraform workflows (the tag Argo CD deploys). Needs the full
# history (actions/checkout with fetch-depth: 0).
#
#   scripts/image_tag.sh            the tag
#   scripts/image_tag.sh --images   the image names, one per line
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/images.sh
if [ "${1:-}" = "--images" ]; then
  for spec in "${IMAGES[@]}"; do echo "${spec%%|*}"; done
else
  inputs_tag
fi
