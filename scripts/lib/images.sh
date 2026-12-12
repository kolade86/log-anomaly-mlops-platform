# shellcheck shell=bash disable=SC2034  # IMAGES and INPUTS are for the scripts that source this
# Our images: what they're built from and how they're tagged. Sourced by
# scripts/kind_images.sh (kind) and scripts/image_tag.sh (the images and terraform workflows).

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
        ':(exclude).github' ':(exclude)terraform' ':(exclude)infra_tests')

# The tag: the last commit that changed an image input (12 hex digits).
inputs_tag() { git log -1 --format=%h --abbrev=12 -- "${INPUTS[@]}"; }

inputs_clean() { [ -z "$(git status --porcelain -- "${INPUTS[@]}")" ]; }

# build_image <name> <Dockerfile> <context> <target> <tag>: log-anomaly/<name>:<tag>
build_image() {
  local name=$1 file=$2 ctx=$3 target=$4 tag=$5
  if docker image inspect "log-anomaly/$name:$tag" >/dev/null 2>&1; then
    echo "log-anomaly/$name:$tag: present"
    return
  fi
  echo "building log-anomaly/$name:$tag"
  docker build -q --platform linux/amd64 -f "$file" ${target:+--target "$target"} \
    --build-arg "GIT_SHA=$tag" -t "log-anomaly/$name:$tag" "$ctx" >/dev/null
}
