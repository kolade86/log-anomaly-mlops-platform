#!/usr/bin/env bash
# Bring up the platform on a local kind cluster: the same split as Terraform on EKS
# (terraform/modules/cluster). Argo CD deploys what CI builds (the three Applications);
# this script installs everything else, with Helm.
#
#   TARGET_REVISION=main scripts/kind_up.sh [--wait]
#
# 1. starts the two external services in compose (objectstore and postgres stand in for
#    S3 and RDS) and attaches them to the kind Docker network;
# 2. creates the cluster: 1 control plane, 4 platform and 1 training worker, each sized
#    like a t3.medium (deploy/kind/gen_config.py);
# 3. loads our images (scripts/kind_images.sh load);
# 4. installs Argo CD and platform-base (the namespaces, priority classes and external
#    services), creates the Secrets from .env (EKS: Secrets Manager and ESO), then the
#    add-ons: metrics-server, kube-prometheus-stack, Argo Rollouts (charts pinned in
#    deploy/addons.yaml);
# 5. installs the Applications (deploy/argocd/applications): Argo CD then deploys
#    log-anomaly, mlflow and airflow from Git: the repo PIPELINE_REPO_URL (.env) names, at
#    TARGET_REVISION (default main).
# --wait: then wait until every Application is Synced and Healthy, and print the time.
#
# Safe to re-run: every step checks what's already there.
set -euo pipefail
cd "$(dirname "$0")/.."

CLUSTER=log-anomaly
TARGET_REVISION=${TARGET_REVISION:-main}
ENV_NAME=${ENV_NAME:-kind}
WAIT=false
[ "${1:-}" = "--wait" ] && WAIT=true
START=$(date +%s)

die() { echo "kind_up: $*" >&2; exit 1; }
step() { echo; echo "== $* ($(( $(date +%s) - START )) s)"; }

# install_addon <name>: the chart pinned in deploy/addons.yaml, with its values
# (deploy/values/<name>/values.yaml, then kind.yaml if there is one)
# (tr: Windows Python ends its lines with \r\n; read would keep the \r in the namespace)
install_addon() {
  local name=$1 repo chart version ns args=()
  read -r repo chart version ns < <(python -c '
import sys, yaml
a = yaml.safe_load(open("deploy/addons.yaml"))[sys.argv[1]]
assert "kind" in a["envs"], sys.argv[1] + " is not for kind"
print(a["repo"], a["chart"], a["version"], a["namespace"])' "$name" | tr -d '\r')
  for f in values.yaml kind.yaml; do
    [ -f "deploy/values/$name/$f" ] && args+=(-f "deploy/values/$name/$f")
  done
  helm upgrade --install "$name" "$chart" --repo "$repo" --version "$version" -n "$ns" \
    --create-namespace "${args[@]}" --wait --timeout 10m >/dev/null
  echo "$name $version ($ns)"
}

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

step "Argo CD"
install_addon argocd

step "platform-base: namespaces, priority classes, external services"
helm upgrade --install platform-base deploy/charts/platform-base -n kube-system \
  -f deploy/charts/platform-base/values-kind.yaml --wait >/dev/null
echo "platform-base"

step "secrets (from .env)"
apply_secret() {  # namespace name key=value...
  local ns=$1 name=$2; shift 2
  local args=()
  for kv in "$@"; do args+=(--from-literal="$kv"); done
  kubectl create secret generic "$name" -n "$ns" "${args[@]}" --dry-run=client -o yaml |
    kubectl apply -f - >/dev/null
  echo "secret $ns/$name"
}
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
# repo URL isn't secret, but it stays out of Git (it names the owner)
apply_secret airflow airflow-pipeline \
  "objectstore-conn={\"conn_type\": \"aws\", \"login\": \"$OBJECTSTORE_ACCESS_KEY\", \"password\": \"$OBJECTSTORE_SECRET_KEY\", \"extra\": {\"endpoint_url\": \"http://objectstore.external:8333\"}}" \
  "repo-url=$PIPELINE_REPO_URL"
apply_secret log-anomaly objectstore \
  "AWS_ACCESS_KEY_ID=$OBJECTSTORE_ACCESS_KEY" "AWS_SECRET_ACCESS_KEY=$OBJECTSTORE_SECRET_KEY"
apply_secret monitoring grafana-admin "admin-user=admin" "admin-password=$GRAFANA_ADMIN_PASSWORD"

step "add-ons: metrics-server, kube-prometheus-stack, Argo Rollouts"
for addon in metrics-server kube-prometheus-stack argo-rollouts; do install_addon "$addon"; done

step "Applications: log-anomaly, mlflow, airflow at $TARGET_REVISION ($ENV_NAME)"
# the same chart Terraform installs on EKS (there, with what Git can't know: the
# registry, buckets, region and secret names)
helm upgrade --install applications deploy/argocd/applications -n argocd \
  --set-string "repoURL=$PIPELINE_REPO_URL" --set-string "targetRevision=$TARGET_REVISION" \
  --set-string "env=$ENV_NAME" >/dev/null
kubectl -n argocd get applications.argoproj.io

if $WAIT; then
  step "waiting until every Application is Synced and Healthy"
  deadline=$(( $(date +%s) + 1800 ))
  while :; do
    status=$(kubectl get applications -n argocd \
      -o jsonpath='{range .items[*]}{.metadata.name} {.status.sync.status} {.status.health.status}{"\n"}{end}')
    total=$(grep -c . <<<"$status" || true)
    ok=$(grep -c ' Synced Healthy$' <<<"$status" || true)
    if [ "$total" -ge 3 ] && [ "$ok" = "$total" ]; then break; fi
    [ "$(date +%s)" -lt "$deadline" ] || { echo "$status"; die "not all Synced/Healthy after 30 min"; }
    sleep 10
  done
  echo "$status" | column -t
fi
step "done"
echo "UIs: scripts/kind_ports.sh"
