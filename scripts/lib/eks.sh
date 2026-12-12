# shellcheck shell=bash
# Shared by the EKS scripts (sourced): terraform outputs, the kubeconfig context, and a
# kubectl that matches the cluster.

TF_DIR=terraform/environments/sandbox
CONTEXT=log-anomaly-eks
START=${START:-$(date +%s)}

die() { echo "${0##*/}: $*" >&2; exit 1; }
step() { echo; echo "== $* ($(( $(date +%s) - START )) s)"; }

tf_out() { terraform -chdir="$TF_DIR" output -raw "$1"; }
tf_out_json() { terraform -chdir="$TF_DIR" output -json "$1"; }

# The cluster's Kubernetes minor version (terraform/environments/sandbox: kubernetes_version).
cluster_minor() {
  local v
  v=$(tf_out kubernetes_version 2>/dev/null || true)
  [ -n "$v" ] || v=$(sed -n '/variable "kubernetes_version"/,/^}/s/.*default *= *"\(1\.[0-9]*\)".*/\1/p' \
    "$TF_DIR/variables.tf")
  echo "${v#1.}"
}

# kubectl supports a cluster one minor version older or newer than itself. This machine
# may have several (an old one first on PATH): use the first within one minor of the
# cluster, newest first, and say which. KUBECTL=<path> overrides.
find_kubectl() {
  local want best="" best_minor=-1 k v m
  want=$(cluster_minor)
  if [ -n "${KUBECTL:-}" ]; then
    best=$KUBECTL
  else
    local candidates=()
    # on PATH, plus where Docker Desktop and WinGet put theirs (one entry per binary)
    while IFS= read -r k; do candidates+=("$k"); done < <(
      { type -ap kubectl 2>/dev/null
        for k in "/c/Program Files/Docker/Docker/resources/bin/kubectl" \
                 "$HOME/AppData/Local/Microsoft/WinGet/Links/kubectl" /usr/local/bin/kubectl; do
          [ -x "$k" ] || [ -x "$k.exe" ] && echo "$k"
        done; } | sed 's/\.exe$//' | awk '!seen[$0]++')
    for k in "${candidates[@]}"; do
      v=$("$k" version --client -o json 2>/dev/null | sed -n 's/.*"minor": *"\([0-9]*\).*/\1/p' | head -1)
      [ -n "$v" ] || continue
      m=$v
      echo "  found $k (1.$m)" >&2
      if [ $(( m - want )) -le 1 ] && [ $(( want - m )) -le 1 ] && [ "$m" -gt "$best_minor" ]; then
        best=$k best_minor=$m
      fi
    done
  fi
  [ -n "$best" ] || die "no kubectl within one minor version of the cluster (1.$want); install one, or set KUBECTL=<path>"
  KUBECTL=$best
  export KUBECTL
  echo "kubectl: $KUBECTL ($("$KUBECTL" version --client -o json | sed -n 's/.*"gitVersion": *"\([^"]*\)".*/\1/p' | head -1)), cluster 1.$want" >&2
}

kubectl() { "$KUBECTL" --context "$CONTEXT" "$@"; }
