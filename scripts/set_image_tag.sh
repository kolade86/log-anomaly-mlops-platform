#!/usr/bin/env bash
# Write our images' tag into the EKS values files (the lines marked "# eks-image-tag"):
# Argo CD deploys what Git names, and Terraform never passes a tag. The images workflow
# runs this on main after pushing the images, and commits the change (tag-commit); run
# it by hand only to deploy another tag (then commit it in a PR).
#
#   scripts/set_image_tag.sh [tag]   default: scripts/image_tag.sh (the last commit that
#                                    changed an image input: what the images workflow pushes)
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/images.sh  # inputs_tag
FILES=(deploy/charts/log-anomaly/values-eks.yaml deploy/charts/mlflow/values-eks.yaml
       deploy/values/airflow/eks.yaml)

TAG=${1:-$(inputs_tag)}
[[ $TAG =~ ^[0-9a-f]{7,40}$ ]] || { echo "set_image_tag: not a git SHA: $TAG" >&2; exit 1; }
for f in "${FILES[@]}"; do
  grep -q '# eks-image-tag' "$f" || { echo "set_image_tag: no eks-image-tag line in $f" >&2; exit 1; }
  sed -i "s/\"[0-9a-f]\{7,40\}\"\(.*# eks-image-tag\)/\"$TAG\"\1/" "$f"
done
echo "image tag $TAG:"
grep -n '# eks-image-tag' "${FILES[@]}"
