#!/usr/bin/env bash
# Port-forward the platform's UIs on EKS to 127.0.0.1 (Ctrl-C stops them all), as
# scripts/kind_ports.sh does on kind. A namespace that doesn't exist yet (before Argo CD
# has synced) is skipped and reported.
#
#   scripts/eks_ports.sh               start the forwards (refuses if its own are running)
#   scripts/eks_ports.sh --restart     stop this script's own forwards, then start again
#   scripts/eks_ports.sh --passwords   print the UIs' admin passwords
#
# A forward sticks to the pod it started on: when a rollout or a drain replaces that
# pod, the forward breaks (stage 9 hit this 3 times). Then use --restart. It stops only
# the forwards this script started (their PIDs are in a file, and each must still be a
# kubectl port-forward); nothing else is touched.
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

# The kubeconfig context, refreshed on every run (reads the cluster's endpoint: aws eks
# describe-cluster). Each session is a new sandbox account, but the context keeps its
# name: an old one points at the previous account's cluster and fails with "no such
# host". The account printed is the one in the context's cluster ARN, after the refresh.
region=$(tf_out region)
cluster=$(tf_out cluster_name)
aws eks update-kubeconfig --name "$cluster" --region "$region" --alias "$CONTEXT" >/dev/null
cluster_arn=$("$KUBECTL" config view -o "jsonpath={.contexts[?(@.name==\"$CONTEXT\")].context.cluster}")
account=$(cut -d: -f5 <<<"$cluster_arn")
[ -n "$account" ] || die "kubeconfig: context $CONTEXT has no cluster ARN after update-kubeconfig"
echo "kubeconfig: context $CONTEXT -> cluster $cluster, account $account, $region"

case "${1:-}" in
  "" | --restart | --passwords) ;;
  *) echo "usage: $0 [--restart | --passwords]" >&2; exit 2 ;;
esac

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
# detached or its terminal closed)
PID_FILE="${TMPDIR:-/tmp}/log-anomaly-eks-ports.pids"
running=()
if [ -f "$PID_FILE" ]; then
  while read -r pid; do
    [ -n "$pid" ] || continue
    # only a kubectl port-forward (a PID can be reused by another program)
    if grep -qa port-forward "/proc/$pid/cmdline" 2>/dev/null; then
      running+=("$pid")
    fi
  done <"$PID_FILE"
fi
if [ "${#running[@]}" -gt 0 ] && [ "${1:-}" != "--restart" ]; then
  echo "this script's forwards are already running (PIDs ${running[*]})." >&2
  echo "If a UI stopped answering (its pod was replaced): $0 --restart" >&2
  exit 1
fi
for pid in "${running[@]}"; do
  kill "$pid" 2>/dev/null && echo "stopped the earlier forward (PID $pid)"
done
rm -f "$PID_FILE"

pids=()
cleanup() {
  if [ "${#pids[@]}" -gt 0 ]; then kill "${pids[@]}" 2>/dev/null || true; fi
  rm -f "$PID_FILE"
}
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
