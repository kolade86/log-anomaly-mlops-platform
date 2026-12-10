#!/usr/bin/env bash
# List what this project stores on the laptop, with sizes, then delete it
# after a y/N confirmation.
#
#   scripts/clean_local.sh --dry-run   only list
#   scripts/clean_local.sh             delete what `dvc pull` or the download
#                                      can restore: data/download, data/raw,
#                                      data/splits, data/features, artifacts
#                                      (parser, model, metrics), .dvc/cache,
#                                      .dvc/tmp, local mlruns/mlartifacts,
#                                      Airflow's task logs and any leftover task
#                                      workspaces (.airflow), and the replay
#                                      results (.replay)
#   scripts/clean_local.sh --all       also delete the Docker volumes (object
#                                      store, with the prediction capture;
#                                      Postgres, which holds both the MLflow and
#                                      the Airflow databases; Prometheus,
#                                      Alertmanager and Grafana) and the images
#                                      pulled or built for this project
#                                      (including the Airflow, API and monitor
#                                      images and the Trivy scanner); the data
#                                      must then be downloaded again
#
# Touches only paths inside this repo, and this project's own Docker volumes
# and images. .venv, .env and .dvc/config.local are listed but always kept.
set -euo pipefail

ROOT="$(cd "$(dirname "$0")/.." && pwd)"
cd "$ROOT"
[ -f compose.yaml ] && grep -q '^name = "log-anomaly"' pyproject.toml \
  || { echo "refusing: $ROOT is not the log-anomaly repo" >&2; exit 1; }

MODE=default
case "${1:-}" in
  "") ;;
  --dry-run) MODE=dry-run ;;
  --all) MODE=all ;;
  -h|--help) sed -n '2,25p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "unknown option: $1 (use --dry-run or --all)" >&2; exit 2 ;;
esac

LOCAL_PATHS=(data/download data/raw data/splits data/features artifacts .dvc/cache .dvc/tmp
  mlruns mlartifacts .airflow/logs .airflow/workspaces .replay)
KEPT_PATHS=(.venv .env .dvc/config.local)
VOLUMES=(log-anomaly_objectstore-data log-anomaly_postgres-data log-anomaly_prometheus-data
  log-anomaly_alertmanager-data log-anomaly_grafana-data)
# The images in compose.yaml, the base images of our builds (a FROM line, or the
# *_IMAGE build argument it names), and the Trivy image CI scans with.
mapfile -t IMAGES < <({
  sed -n 's/^ *image: *//p' compose.yaml
  sed -n 's/^FROM \([^$ ][^ ]*\).*/\1/p; s/^ARG [A-Z_]*_IMAGE=//p' docker/*/Dockerfile | sort -u
  sed -n 's/^ *TRIVY_IMAGE: *//p' .github/workflows/ci.yml
  } | grep '[:/]' |  # drop build-stage names (FROM build)
  # repo:tag@digest -> repo@digest: an image pulled by digest has no tag, and
  # docker image rm accepts repo@digest but not tag@digest.
  sed 's/^\([^@]*\):[^:@/]*@\(sha256:.*\)$/\1@\2/' | sort -u
)

# An image's size, by repo:tag or repo@digest (image ls hides untagged images).
image_size() {
  docker image inspect "$1" --format '{{.Size}}' 2>/dev/null |
    awk '{printf "%.0fMB\n", $1 / 1000000}'
}
size_of() { if [ -e "$1" ]; then du -sh "$1" 2>/dev/null | cut -f1; else echo "-"; fi; }
have_docker() { command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; }

echo "Stored by this project ($ROOT):"
echo
echo "  Restorable with dvc pull or the download, or generated logs (removed by default):"
for p in "${LOCAL_PATHS[@]}"; do printf '    %-22s %s\n' "$p" "$(size_of "$p")"; done
echo
echo "  Kept (never removed by this script):"
for p in "${KEPT_PATHS[@]}"; do printf '    %-22s %s\n' "$p" "$(size_of "$p")"; done
echo
echo "  Docker (removed only with --all):"
if have_docker; then
  df=$(docker system df -v 2>/dev/null)
  for v in "${VOLUMES[@]}"; do
    size=$(awk -v v="$v" '$1 == v {print $NF}' <<<"$df")
    printf '    %-45s %s\n' "volume $v" "${size:--}"
  done
  for i in "${IMAGES[@]}"; do
    size=$(image_size "$i")
    printf '    %-45s %s\n' "image $i" "${size:--}"
  done
else
  echo "    (Docker is not running; sizes unknown)"
fi
echo

if [ "$MODE" = dry-run ]; then echo "Dry run: nothing deleted."; exit 0; fi

if [ "$MODE" = all ]; then
  echo "WARNING: --all also deletes the Docker volumes and images above. Everything"
  echo "pushed with dvc push and every MLflow run is lost, and the data must be"
  echo "downloaded again."
  echo "Delete the paths, volumes and images above? [y/N]"
else
  echo "Delete the restorable paths above? [y/N]"
fi
read -r answer || answer=""
case "$answer" in y|Y|yes|YES) ;; *) echo "Nothing deleted."; exit 0 ;; esac

# Delete only files Git ignores, so tracked files such as data/splits/.gitignore
# are never touched; then remove the directories that are left empty.
for p in "${LOCAL_PATHS[@]}"; do
  [ -e "$p" ] || continue
  case "$p" in
    .airflow/*)
      # Entirely ignored and generated (a leftover workspace is a whole Git
      # clone, which git ls-files won't list): empty it, but keep the folder
      # that compose mounts.
      git check-ignore -q "$p" || { echo "refusing: $p is not ignored by Git" >&2; exit 1; }
      chmod -R u+w "$p" 2>/dev/null || true
      find "$p" -mindepth 1 -delete
      ;;
    *)
      git ls-files -z --others --ignored --exclude-standard -- "$p" | xargs -0 -r rm -f --
      find "$p" -depth -type d -empty -delete
      ;;
  esac
  echo "removed $p"
done

if [ "$MODE" = all ]; then
  if have_docker; then
    # Compose needs the variables to parse the file, even to stop it.
    OBJECTSTORE_ACCESS_KEY=unused OBJECTSTORE_SECRET_KEY=unused \
      POSTGRES_ADMIN_PASSWORD=unused MLFLOW_DB_USER=unused MLFLOW_DB_PASSWORD=unused \
      AIRFLOW_DB_USER=unused AIRFLOW_DB_PASSWORD=unused AIRFLOW_ADMIN_PASSWORD=unused \
      AIRFLOW_FERNET_KEY=unused AIRFLOW_API_SECRET_KEY=unused AIRFLOW_JWT_SECRET=unused \
      PIPELINE_REPO_URL=unused MODEL_VERSION=1 GRAFANA_ADMIN_PASSWORD=unused \
      docker compose --profile compare down -v
    for i in "${IMAGES[@]}"; do
      docker image rm "$i" >/dev/null 2>&1 && echo "removed image $i" || true
    done
  else
    echo "Docker is not running: the volumes and images were not removed." >&2
    exit 1
  fi
fi
echo "Done."
