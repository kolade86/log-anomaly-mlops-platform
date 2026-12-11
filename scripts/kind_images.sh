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
# in stage 11. Third-party images are pulled by the nodes themselves (pinned by digest).
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=log-anomaly
# name|Dockerfile|build context|node pool|build target (empty: the Dockerfile's last stage)
IMAGES=(
  "api|docker/api/Dockerfile|.|platform|"
  "monitor|docker/monitor/Dockerfile|.|platform|"
  "mlflow|docker/mlflow/Dockerfile|docker/mlflow|platform|"
  "airflow|docker/airflow/Dockerfile|.|platform|airflow"
  "pipeline|docker/airflow/Dockerfile|.|training|pipeline"  # the task pods
)
# Everything an image may be built from: the repo, minus folders that never go into one.
INPUTS=(. ':(exclude)docs' ':(exclude)deploy' ':(exclude)monitoring' ':(exclude)scripts'
        ':(exclude).github')
# The values files that name the tag (a line marked "# kind-image-tag").
PINNED=(deploy/charts/log-anomaly/values-kind.yaml deploy/charts/mlflow/values-kind.yaml
        deploy/values/airflow/kind.yaml)

die() { echo "kind_images: $*" >&2; exit 1; }

inputs_tag() { git log -1 --format=%h --abbrev=12 -- "${INPUTS[@]}"; }

inputs_clean() { [ -z "$(git status --porcelain -- "${INPUTS[@]}")" ]; }

pinned_tag() {
  local tags
  tags=$(sed -n 's/.*"\([0-9a-f]\{7,40\}\)".*# kind-image-tag.*/\1/p' "${PINNED[@]}" | sort -u)
  [ "$(wc -l <<<"$tags")" = 1 ] && [ -n "$tags" ] ||
    die "the kind values files don't pin one tag: $(echo $tags)"
  echo "$tags"
}

build() {
  local tag=$1 name file ctx pool target
  inputs_clean || die "uncommitted changes to image inputs: commit them first (the tag is a commit)"
  [ "$(inputs_tag)" = "$tag" ] ||
    die "the checkout's image inputs are at $(inputs_tag), not $tag: check out the pinned commit"
  for spec in "${IMAGES[@]}"; do
    IFS='|' read -r name file ctx pool target <<<"$spec"
    if docker image inspect "log-anomaly/$name:$tag" >/dev/null 2>&1; then
      echo "log-anomaly/$name:$tag: present"
      continue
    fi
    echo "building log-anomaly/$name:$tag"
    docker build -q -f "$file" ${target:+--target "$target"} --build-arg "GIT_SHA=$tag" \
      -t "log-anomaly/$name:$tag" "$ctx" >/dev/null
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
