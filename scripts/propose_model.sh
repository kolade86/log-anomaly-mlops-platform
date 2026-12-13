#!/usr/bin/env bash
# Propose a model version for production: edit only the API's `modelVersion` line, then
# print what to commit. Git is the gate: the merged PR starts the canary (Argo Rollouts),
# and the reconcile CronJob moves `champion` once the rollout is complete.
#
#   scripts/propose_model.sh N [--env eks|kind] [--allow-demo]
#
# It reads MLflow (MLFLOW_TRACKING_URI, default http://127.0.0.1:5000: scripts/eks_ports.sh
# or kind_ports.sh) and refuses unless vN exists, is READY, and passed the gates
# (gate_result=pass on the version and on its run, as the API checks). A demo version
# (tag `demo`, scripts/demo_bad_model.py) is refused unless --allow-demo, with a warning.
# A version that failed the gates is always refused.
#
# It never commits, pushes or opens a pull request.
set -euo pipefail
cd "$(dirname "$0")/.."

usage() { echo "usage: $0 N [--env eks|kind] [--allow-demo]" >&2; exit 2; }
VERSION="" ENV_NAME=eks ALLOW_DEMO=0
while [ $# -gt 0 ]; do
  case "$1" in
    --env) [ $# -ge 2 ] || usage; ENV_NAME=$2; shift 2 ;;
    --allow-demo) ALLOW_DEMO=1; shift ;;
    -*) usage ;;
    *) [ -z "$VERSION" ] || usage; VERSION=$1; shift ;;
  esac
done
[[ "$VERSION" =~ ^[1-9][0-9]*$ ]] || usage
case "$ENV_NAME" in eks|kind) ;; *) usage ;; esac
FILE=deploy/charts/log-anomaly/values-$ENV_NAME.yaml
TRACKING=${MLFLOW_TRACKING_URI:-http://127.0.0.1:5000}
PYTHON=${PYTHON:-python}

# exactly one modelVersion line, under api:
n=$(grep -cE '^  modelVersion:' "$FILE" || true)
[ "$n" = 1 ] || { echo "$FILE: expected one '  modelVersion:' line, found $n" >&2; exit 1; }
current=$(sed -nE 's/^  modelVersion: *"?([0-9]*)"?.*/\1/p' "$FILE")
if [ "$current" = "$VERSION" ]; then
  echo "$FILE already pins v$VERSION: nothing to do"
  exit 0
fi

# the registry's word on vN (standard library: no MLflow client needed)
"$PYTHON" -I - "$TRACKING" "$VERSION" "$ALLOW_DEMO" <<'PY'
import json, sys, urllib.error, urllib.parse, urllib.request

base, version, allow_demo = sys.argv[1].rstrip("/"), sys.argv[2], sys.argv[3] == "1"
NAME = "log-anomaly-detector"


def get(path, **params):
    url = f"{base}/api/2.0/mlflow/{path}?{urllib.parse.urlencode(params)}"
    try:
        with urllib.request.urlopen(url, timeout=10) as r:
            return json.load(r)
    except urllib.error.HTTPError as exc:
        if exc.code in (400, 404):
            return None
        raise
    except OSError as exc:
        sys.exit(f"MLflow at {base} unreachable ({exc}): scripts/eks_ports.sh or kind_ports.sh")


got = get("model-versions/get", name=NAME, version=version)
if got is None:
    sys.exit(f"refused: {NAME} v{version} doesn't exist in {base}")
mv = got["model_version"]
tags = {t["key"]: t["value"] for t in mv.get("tags", [])}
if mv.get("status") != "READY":
    sys.exit(f"refused: v{version} isn't READY ({mv.get('status')})")
run = get("runs/get", run_id=mv["run_id"]) or {}
run_tags = {t["key"]: t["value"] for t in run.get("run", {}).get("data", {}).get("tags", [])}
gate, run_gate = tags.get("gate_result"), run_tags.get("gate_result")
demo = tags.get("demo")
if demo:
    if not allow_demo:
        sys.exit(f"refused: v{version} is a demo version (demo: {demo}, gate_result: {gate}); "
                 "--allow-demo to propose it anyway, for a canary abort test only")
    print(f"WARNING: v{version} is a DEMO version (demo: {demo}, gate_result: {gate}, "
          f"its run's gate_result: {run_gate}). For a canary abort test only: never merge "
          "this to main.", file=sys.stderr)
    if run_gate != "pass":
        print("WARNING: its run didn't pass the gates, so the API will refuse to load it: "
              "the canary never gets ready and Argo Rollouts aborts it at the progress "
              "deadline (not through the analysis).", file=sys.stderr)
elif gate != "pass" or run_gate != "pass":
    sys.exit(f"refused: v{version} didn't pass the gates (version gate_result: "
             f"{gate or 'missing'}, run gate_result: {run_gate or 'missing'})")
print(f"v{version}: {mv.get('description') or 'no description'}"[:300])
PY

sed -i -E "s/^(  modelVersion: *)\"?[0-9]*\"?/\1\"$VERSION\"/" "$FILE"
echo
git --no-pager diff -- "$FILE"
cat <<EOF

$FILE now pins v$VERSION (was v${current:-none}). Nothing is committed or pushed. To propose it:

  git switch -c model/v$VERSION
  git commit -m "deploy(api): propose model v$VERSION" -- $FILE
  git push -u origin model/v$VERSION

then open a pull request on GitHub. Once it's merged, Argo CD syncs and Argo Rollouts runs
the canary (docs/runbook-eks.md, "Model release"); champion moves only when it completes.
EOF
