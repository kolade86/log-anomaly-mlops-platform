#!/usr/bin/env bash
# Bring up the platform on a local kind cluster, from Git (the stand-in for Terraform).
#
#   TARGET_REVISION=main scripts/kind_up.sh [--wait]
#
# 1. starts the two external services in compose (objectstore and postgres stand in for
#    S3 and RDS) and attaches them to the kind Docker network;
# 2. creates the cluster: 1 control plane, 4 platform and 1 training worker, each sized
#    like a t3.medium (deploy/kind/gen_config.py);
# 3. loads our images (scripts/kind_images.sh load);
# 4. creates the namespaces and the Secrets, from .env (stage 10: Secrets Manager + ESO);
# 5. installs Argo CD (Helm, pinned) and applies the root Application, which installs
#    everything else from Git: the repo PIPELINE_REPO_URL (.env) names, at
#    TARGET_REVISION (default main).
# --wait: then wait until every Application is Synced and Healthy, and print the time.
#
# Safe to re-run: every step checks what's already there.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=log-anomaly
TARGET_REVISION=${TARGET_REVISION:-main}
ENV_NAME=${ENV_NAME:-kind}
ARGOCD_CHART_VERSION=10.20.9
WAIT=false
[ "${1:-}" = "--wait" ] && WAIT=true
START=$(date +%s)

die() { echo "kind_up: $*" >&2; exit 1; }
step() { echo; echo "== $* ($(( $(date +%s) - START )) s)"; }

for tool in docker kind kubectl helm; do
  command -v "$tool" >/dev/null || die "$tool is not installed"
done
[ -f .env ] || die ".env is missing (copy .env.example)"
# .env is gitignored, so shellcheck can't follow it (CI has none)
set -a
# shellcheck source=/dev/null
. ./.env
set +a

step "external services: objectstore and postgres (compose)"
docker compose up -d --wait objectstore postgres
for c in log-anomaly-objectstore-1 log-anomaly-postgres-1; do
  docker network inspect kind >/dev/null 2>&1 || docker network create kind >/dev/null
  if ! grep -q '"kind"' <<<"$(docker inspect -f '{{json .NetworkSettings.Networks}}' "$c")"; then
    docker network connect kind "$c"
    echo "attached $c to the kind network"
  fi
done

step "cluster $CLUSTER"
if grep -qx "$CLUSTER" <<<"$(kind get clusters 2>/dev/null)"; then
  echo "exists"
else
  mkdir -p .kind
  python deploy/kind/gen_config.py > .kind/cluster.yaml
  kind create cluster --config .kind/cluster.yaml --wait 180s
fi
kubectl config use-context "kind-$CLUSTER" >/dev/null
kubectl get nodes -L pool \
  -o custom-columns='NODE:.metadata.name,POOL:.metadata.labels.pool,MEMORY:.status.allocatable.memory,CPU:.status.allocatable.cpu'

step "our images"
bash scripts/kind_images.sh load

step "namespaces and secrets (from .env)"
apply_secret() {  # namespace name key=value...
  local ns=$1 name=$2; shift 2
  local args=()
  for kv in "$@"; do args+=(--from-literal="$kv"); done
  kubectl create secret generic "$name" -n "$ns" "${args[@]}" --dry-run=client -o yaml |
    kubectl apply -f - >/dev/null
  echo "secret $ns/$name"
}
for ns in argocd mlflow airflow log-anomaly monitoring; do
  kubectl create namespace "$ns" --dry-run=client -o yaml | kubectl apply -f - >/dev/null
done
apply_secret mlflow mlflow \
  "MLFLOW_BACKEND_STORE_URI=postgresql://$MLFLOW_DB_USER:$MLFLOW_DB_PASSWORD@postgres.external:5432/mlflow" \
  "AWS_ACCESS_KEY_ID=$OBJECTSTORE_ACCESS_KEY" "AWS_SECRET_ACCESS_KEY=$OBJECTSTORE_SECRET_KEY"
apply_secret airflow airflow-metadata \
  "connection=postgresql+psycopg2://$AIRFLOW_DB_USER:$AIRFLOW_DB_PASSWORD@postgres.external:5432/airflow"
apply_secret airflow airflow-fernet-key "fernet-key=$AIRFLOW_FERNET_KEY"
apply_secret airflow airflow-api-secret-key "api-secret-key=$AIRFLOW_API_SECRET_KEY"
apply_secret airflow airflow-jwt-secret "jwt-secret=$AIRFLOW_JWT_SECRET"
apply_secret airflow airflow-admin "password=$AIRFLOW_ADMIN_PASSWORD"
apply_secret airflow objectstore \
  "AWS_ACCESS_KEY_ID=$OBJECTSTORE_ACCESS_KEY" "AWS_SECRET_ACCESS_KEY=$OBJECTSTORE_SECRET_KEY"
# what the DAG's tasks read (an Airflow connection and a variable, as in compose); the
# repo URL isn't secret, but it stays out of Git like the root app's
apply_secret airflow airflow-pipeline \
  "objectstore-conn={\"conn_type\": \"aws\", \"login\": \"$OBJECTSTORE_ACCESS_KEY\", \"password\": \"$OBJECTSTORE_SECRET_KEY\", \"extra\": {\"endpoint_url\": \"http://objectstore.external:8333\"}}" \
  "repo-url=$PIPELINE_REPO_URL"
apply_secret log-anomaly objectstore \
  "AWS_ACCESS_KEY_ID=$OBJECTSTORE_ACCESS_KEY" "AWS_SECRET_ACCESS_KEY=$OBJECTSTORE_SECRET_KEY"
apply_secret monitoring grafana-admin "admin-user=admin" "admin-password=$GRAFANA_ADMIN_PASSWORD"

step "Argo CD $ARGOCD_CHART_VERSION"
helm upgrade --install argocd argo-cd --repo https://argoproj.github.io/argo-helm \
  --version "$ARGOCD_CHART_VERSION" -n argocd -f deploy/argocd/values.yaml --wait --timeout 10m

step "root Application: deploy/argocd/apps at $TARGET_REVISION ($ENV_NAME)"
# the same chart Terraform installs on EKS (there, with the account's facts)
helm template root deploy/argocd/root -n argocd --set-string "repoURL=$PIPELINE_REPO_URL" \
  --set-string "targetRevision=$TARGET_REVISION" --set-string "env=$ENV_NAME" | kubectl apply -f -

if $WAIT; then
  step "waiting until every Application is Synced and Healthy"
  deadline=$(( $(date +%s) + 1800 ))
  while :; do
    status=$(kubectl get applications -n argocd \
      -o jsonpath='{range .items[*]}{.metadata.name} {.status.sync.status} {.status.health.status}{"\n"}{end}')
    total=$(grep -c . <<<"$status" || true)
    ok=$(grep -c ' Synced Healthy$' <<<"$status" || true)
    if [ "$total" -ge 9 ] && [ "$ok" = "$total" ]; then break; fi
    [ "$(date +%s)" -lt "$deadline" ] || { echo "$status"; die "not all Synced/Healthy after 30 min"; }
    sleep 10
  done
  echo "$status" | column -t
fi
step "done"
echo "UIs: scripts/kind_ports.sh"
