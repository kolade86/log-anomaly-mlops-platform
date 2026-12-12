#!/usr/bin/env bash
# Delete this project's kind cluster (only it). The external services keep running in
# compose, with the registry, the runs and the data: the next kind_up.sh rebuilds the
# platform around them ("rebuild, not restore"). Stop them with:
#   docker compose stop objectstore postgres
set -euo pipefail
CLUSTER=log-anomaly
if grep -qx "$CLUSTER" <<<"$(kind get clusters 2>/dev/null)"; then
  kind delete cluster --name "$CLUSTER"
else
  echo "no kind cluster named $CLUSTER"
fi
