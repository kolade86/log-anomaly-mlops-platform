#!/usr/bin/env bash
# Port-forward the platform's UIs on EKS to 127.0.0.1 (Ctrl-C stops them all), as
# scripts/kind_ports.sh does on kind. A forward sticks to the pod it started on: after a
# rollout replaces that pod, run this again: it first stops the forwards its own last run
# started (their PIDs are in a file; nothing else is touched). A namespace that doesn't
# exist yet (before Argo CD has synced) is skipped and reported.
#
#   Argo CD     http://127.0.0.1:8081   admin / scripts/eks_ports.sh --passwords
#   MLflow      http://127.0.0.1:5000
#   Airflow     http://127.0.0.1:8080   admin / --passwords
#   Grafana     http://127.0.0.1:3000   admin / --passwords
#   Prometheus  http://127.0.0.1:9090
#   API         http://127.0.0.1:8000   (/detect, /info, /health/ready, /metrics)
#   Monitor     http://127.0.0.1:8090   (/status, /alerts, /metrics)
set -euo pipefail
cd "$(dirname "$0")/.."
. scripts/lib/eks.sh
find_kubectl

# the kubeconfig context, if this machine doesn't have it yet (reads the cluster's
# endpoint: aws eks describe-cluster)
if ! grep -qx "$CONTEXT" <<<"$("$KUBECTL" config get-contexts -o name 2>/dev/null)"; then
  region=$(tf_out region)
  aws eks update-kubeconfig --name "$(tf_out cluster_name)" --region "$region" --alias "$CONTEXT" >/dev/null
  echo "kubeconfig: added context $CONTEXT"
fi

if [ "${1:-}" = "--passwords" ]; then
  for s in "argocd argocd-initial-admin-secret password Argo-CD" \
           "airflow airflow-admin password Airflow" \
           "monitoring grafana-admin admin-password Grafana"; do
    read -r ns name key label <<<"$s"
    printf '%-8s %s\n' "$label" "$(kubectl -n "$ns" get secret "$name" -o "jsonpath={.data.$key}" | base64 -d)"
  done
  exit 0
fi

forwards=(
  "argocd svc/argocd-server 8081:80"
  "mlflow svc/mlflow 5000:5000"
  "airflow svc/airflow-api-server 8080:8080"
  "monitoring svc/kube-prometheus-stack-grafana 3000:80"
  "monitoring svc/kube-prometheus-stack-prometheus 9090:9090"
  "log-anomaly svc/api 8000:8000"
  "log-anomaly svc/monitor 8090:8080"
)
# this script's own forwards from an earlier run (still running if that run was
# detached or its terminal closed): stop them, and only them
PID_FILE="${TMPDIR:-/tmp}/log-anomaly-eks-ports.pids"
if [ -f "$PID_FILE" ]; then
  while read -r pid; do
    [ -n "$pid" ] || continue
    # only a kubectl port-forward (a PID can be reused by another program)
    if grep -qa port-forward "/proc/$pid/cmdline" 2>/dev/null; then
      kill "$pid" 2>/dev/null && echo "stopped the earlier forward (PID $pid)"
    fi
  done <"$PID_FILE"
  rm -f "$PID_FILE"
fi

pids=()
cleanup() { kill "${pids[@]}" 2>/dev/null; rm -f "$PID_FILE"; }
trap cleanup EXIT INT TERM
existing=$(kubectl get namespaces -o name)
skipped=()
for f in "${forwards[@]}"; do
  read -r ns target ports <<<"$f"
  if ! grep -qx "namespace/$ns" <<<"$existing"; then
    skipped+=("$ns ($target)")
    continue
  fi
  kubectl port-forward -n "$ns" --address 127.0.0.1 "$target" "$ports" >/dev/null &
  pids+=($!)
  echo "$!" >>"$PID_FILE"
  echo "$target -> http://127.0.0.1:${ports%%:*}"
done
for s in "${skipped[@]}"; do echo "skipped: no namespace $s yet"; done
[ "${#pids[@]}" -gt 0 ] || { echo "nothing to forward"; exit 1; }
wait
