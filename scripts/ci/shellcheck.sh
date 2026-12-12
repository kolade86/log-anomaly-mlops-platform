#!/usr/bin/env bash
# Runs shellcheck over every tracked shell script, the same way locally and in CI (the
# repo-checks workflow): the same pinned image, severity and file list, on a copy
# of the tracked files only, as on a fresh runner.
#
#   scripts/ci/shellcheck.sh
set -euo pipefail
cd "$(dirname "$0")/../.."
IMAGE=koalaman/shellcheck:v0.12.0@sha256:58f379f5dc85dd049c9795f66706745f7cf9c8638f5149f4a5b87c0d42de4149
SEVERITY=style  # everything: style, info, warning, error

mapfile -t files < <(git ls-files '*.sh')
[ ${#files[@]} -gt 0 ] || { echo "no shell scripts tracked" >&2; exit 1; }

# Check a copy that holds only the tracked files (as they are on disk), so a local
# .env or other untracked file can't change the result.
tree=$(mktemp -d)
trap 'rm -rf "$tree"' EXIT
git ls-files -z | tar --null -T - -cf - | tar -xf - -C "$tree"

echo "shellcheck (severity $SEVERITY): ${#files[@]} files"
cd "$tree"
# MSYS_NO_PATHCONV: keep Git Bash on Windows from rewriting the container paths
MSYS_NO_PATHCONV=1 docker run --rm -v "$(pwd -W 2>/dev/null || pwd):/mnt" -w /mnt "$IMAGE" \
  --severity="$SEVERITY" --external-sources "${files[@]}"
echo "shellcheck: clean"
