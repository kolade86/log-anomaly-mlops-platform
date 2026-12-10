#!/usr/bin/env bash
# List what this project stores on the laptop, with sizes, then delete it
# after a y/N confirmation.
#
#   scripts/clean_local.sh --dry-run   only list
#   scripts/clean_local.sh             delete what `dvc pull` or the download
#                                      can restore: data/download, data/raw,
#                                      data/splits, data/features, artifacts,
#                                      .dvc/cache, .dvc/tmp
#   scripts/clean_local.sh --all       also delete the object store (its Docker
#                                      volume) and the SeaweedFS image; the data
#                                      must then be downloaded again
#
# Touches only paths inside this repo, and this project's own Docker volume
# and image. .venv, .env and .dvc/config.local are listed but always kept.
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
  -h|--help) sed -n '2,15p' "$0" | sed 's/^# \{0,1\}//'; exit 0 ;;
  *) echo "unknown option: $1 (use --dry-run or --all)" >&2; exit 2 ;;
esac

LOCAL_PATHS=(data/download data/raw data/splits data/features artifacts .dvc/cache .dvc/tmp)
KEPT_PATHS=(.venv .env .dvc/config.local)
VOLUME=log-anomaly_objectstore-data
IMAGE=$(sed -n 's/^ *image: *//p' compose.yaml | head -1)

size_of() { if [ -e "$1" ]; then du -sh "$1" 2>/dev/null | cut -f1; else echo "-"; fi; }
have_docker() { command -v docker >/dev/null 2>&1 && docker info >/dev/null 2>&1; }

echo "Stored by this project ($ROOT):"
echo
echo "  Restorable with dvc pull or the download (removed by default):"
for p in "${LOCAL_PATHS[@]}"; do printf '    %-22s %s\n' "$p" "$(size_of "$p")"; done
echo
echo "  Kept (never removed by this script):"
for p in "${KEPT_PATHS[@]}"; do printf '    %-22s %s\n' "$p" "$(size_of "$p")"; done
echo
echo "  Docker (removed only with --all):"
if have_docker; then
  vol=$(docker system df -v 2>/dev/null | awk -v v="$VOLUME" '$1 == v {print $NF}')
  img=$(docker image ls "$IMAGE" --format '{{.Size}}' 2>/dev/null | head -1)
  printf '    %-22s %s\n' "volume $VOLUME" "${vol:--}" "image $IMAGE" "${img:--}"
else
  echo "    (Docker is not running; sizes unknown)"
fi
echo

if [ "$MODE" = dry-run ]; then echo "Dry run: nothing deleted."; exit 0; fi

if [ "$MODE" = all ]; then
  echo "WARNING: --all also deletes the object store and its image. Everything"
  echo "pushed with dvc push is lost, and the data must be downloaded again."
  echo "Delete the paths above, the volume $VOLUME and the image $IMAGE? [y/N]"
else
  echo "Delete the restorable paths above? [y/N]"
fi
read -r answer || answer=""
case "$answer" in y|Y|yes|YES) ;; *) echo "Nothing deleted."; exit 0 ;; esac

# Delete only files Git ignores, so tracked files such as data/splits/.gitignore
# are never touched; then remove the directories that are left empty.
for p in "${LOCAL_PATHS[@]}"; do
  [ -e "$p" ] || continue
  git ls-files -z --others --ignored --exclude-standard -- "$p" | xargs -0 -r rm -f --
  find "$p" -depth -type d -empty -delete
  echo "removed $p"
done

if [ "$MODE" = all ]; then
  if have_docker; then
    # Compose needs the variables to parse the file, even to stop it.
    OBJECTSTORE_ACCESS_KEY=unused OBJECTSTORE_SECRET_KEY=unused docker compose down -v
    docker image rm "$IMAGE" 2>/dev/null && echo "removed image $IMAGE" || true
  else
    echo "Docker is not running: the volume and image were not removed." >&2
    exit 1
  fi
fi
echo "Done."
