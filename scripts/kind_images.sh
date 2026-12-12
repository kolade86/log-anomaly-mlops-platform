#!/usr/bin/env bash
# Our images for kind: build them, tag them with a git SHA, load them into the nodes.
#
#   scripts/kind_images.sh build   build the images from the checkout, tagged with the
#                                  last commit that changed an image input (below)
#   scripts/kind_images.sh pin     write that tag into the kind values files (commit it:
#                                  Argo CD deploys what Git names)
#   scripts/kind_images.sh load    load the images the kind values pin into the nodes,
#                                  building any that are missing (only if the checkout's
#                                  image inputs are the pinned commit's)
#
# The tag is a commit, so an image is always reproducible from Git; ECR and digests come
# with the images workflow (EKS). Third-party images are pulled by the nodes themselves
# (pinned by digest).
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=log-anomaly
. scripts/lib/images.sh  # IMAGES, INPUTS, inputs_tag, inputs_clean, build_image
# The values files that name the tag (a line marked "# kind-image-tag").
PINNED=(deploy/charts/log-anomaly/values-kind.yaml deploy/charts/mlflow/values-kind.yaml
        deploy/values/airflow/kind.yaml)

die() { echo "kind_images: $*" >&2; exit 1; }

pinned_tag() {
  local tags
  tags=$(sed -n 's/.*"\([0-9a-f]\{7,40\}\)".*# kind-image-tag.*/\1/p' "${PINNED[@]}" | sort -u)
  [ "$(wc -l <<<"$tags")" = 1 ] && [ -n "$tags" ] ||
    die "the kind values files don't pin one tag: $(tr '\n' ' ' <<<"$tags")"
  echo "$tags"
}

build() {
  local tag=$1 name file ctx pool target
  inputs_clean || die "uncommitted changes to image inputs: commit them first (the tag is a commit)"
  [ "$(inputs_tag)" = "$tag" ] ||
    die "the checkout's image inputs are at $(inputs_tag), not $tag: check out the pinned commit"
  for spec in "${IMAGES[@]}"; do
    IFS='|' read -r name file ctx pool target <<<"$spec"
    build_image "$name" "$file" "$ctx" "$target" "$tag"
  done
}

load() {
  local tag=$1 name file ctx pool target nodes
  for spec in "${IMAGES[@]}"; do
    IFS='|' read -r name file ctx pool target <<<"$spec"
    docker image inspect "log-anomaly/$name:$tag" >/dev/null 2>&1 || build "$tag"
    nodes=$(kubectl get nodes -l "pool=$pool" -o jsonpath='{.items[*].metadata.name}')
    [ -n "$nodes" ] || die "no nodes in pool $pool (is the cluster up?)"
    echo "loading log-anomaly/$name:$tag into the $pool nodes"
    kind load docker-image --name "$CLUSTER" --nodes "${nodes// /,}" "log-anomaly/$name:$tag" >/dev/null
  done
}

pin() {
  local tag=$1 f
  for f in "${PINNED[@]}"; do
    sed -i "s/\"[0-9a-f]\{7,40\}\"\(.*# kind-image-tag\)/\"$tag\"\1/" "$f"
  done
  git diff --stat -- "${PINNED[@]}"
}

case "${1:-}" in
  build) build "$(inputs_tag)" ;;
  pin) pin "$(inputs_tag)" ;;
  load) load "$(pinned_tag)" ;;
  *) sed -n '2,13p' "$0"; exit 2 ;;
esac
