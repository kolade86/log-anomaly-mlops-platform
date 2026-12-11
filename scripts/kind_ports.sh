#!/usr/bin/env bash
# Port-forward the platform's UIs to 127.0.0.1 (Ctrl-C stops them all). A forward sticks
# to the pod it started on: after a rollout replaces that pod, run this again.
#
#   Argo CD     http://127.0.0.1:8081   admin / scripts/kind_ports.sh --argocd-password
#   MLflow      http://127.0.0.1:5000
#   Airflow     http://127.0.0.1:8080   admin / AIRFLOW_ADMIN_PASSWORD (.env)
#   Grafana     http://127.0.0.1:3000   admin / GRAFANA_ADMIN_PASSWORD (.env)
#   Prometheus  http://127.0.0.1:9090
#   API         http://127.0.0.1:8000   (/detect, /info, /health/ready, /metrics)
#   Monitor     http://127.0.0.1:8090   (/status, /alerts, /metrics)
set -euo pipefail
kubectl config use-context kind-log-anomaly >/dev/null

if [ "${1:-}" = "--argocd-password" ]; then
  kubectl -n argocd get secret argocd-initial-admin-secret -o jsonpath='{.data.password}' |
    base64 -d; echo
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
pids=()
trap 'kill "${pids[@]}" 2>/dev/null' EXIT INT TERM
for f in "${forwards[@]}"; do
  read -r ns target ports <<<"$f"
  kubectl port-forward -n "$ns" --address 127.0.0.1 "$target" "$ports" >/dev/null &
  pids+=($!)
  echo "$target -> http://127.0.0.1:${ports%%:*}"
done
wait
