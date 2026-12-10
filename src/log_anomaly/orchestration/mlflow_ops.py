"""The DAG's MLflow calls, run in the pipeline virtualenv (Airflow's has no MLflow).

    python -m log_anomaly.orchestration.mlflow_ops find --key <key>
    python -m log_anomaly.orchestration.mlflow_ops finalize --run-id <id> --key <key> \\
        --dag-run-id <id> --git-ref <ref> --outcome <outcome> --lock <path to dvc.lock>

`find` prints the newest training run already processed for the key
(registered, rejected or already registered) as JSON, or {}.
`finalize` tags the training run with the pipeline facts (`pipeline_key`,
`airflow_dag_run_id`, `git_ref`, `pipeline_outcome`) and logs the final
dvc.lock as the artifact `pipeline/dvc.lock`, so the run's lineage is complete
although Airflow never commits.

Each prints one JSON line on stdout (the last line is the result).
"""

from __future__ import annotations

import argparse
import json
import os

from log_anomaly.orchestration.pipeline import PROCESSED
from log_anomaly.registry.register import EXPERIMENT  # light: no pandas or scikit-learn

LOCK_ARTIFACT = "pipeline"


def find(client, key: str) -> dict:
    exp = client.get_experiment_by_name(EXPERIMENT)
    if exp is None:
        return {}
    runs = client.search_runs(
        [exp.experiment_id],
        filter_string=f"tags.pipeline_key = '{key}'",
        order_by=["attributes.start_time DESC"],
    )
    for run in runs:
        outcome = run.data.tags.get("pipeline_outcome")
        if outcome in PROCESSED:
            return {
                "run_id": run.info.run_id,
                "outcome": outcome,
                "dag_run_id": run.data.tags.get("airflow_dag_run_id"),
            }
    return {}


def finalize(client, run_id, key, dag_run_id, git_ref, outcome, lock) -> dict:
    tags = {
        "pipeline_key": key,
        "airflow_dag_run_id": dag_run_id,
        "git_ref": git_ref,
        "pipeline_outcome": outcome,
    }
    for name, value in tags.items():
        client.set_tag(run_id, name, value)
    client.log_artifact(run_id, lock, artifact_path=LOCK_ARTIFACT)
    return {"run_id": run_id, **tags}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="The training DAG's MLflow calls.")
    sub = ap.add_subparsers(dest="command", required=True)
    f = sub.add_parser("find")
    f.add_argument("--key", required=True)
    z = sub.add_parser("finalize")
    for name in ("--run-id", "--key", "--dag-run-id", "--git-ref", "--outcome", "--lock"):
        z.add_argument(name, required=True)
    args = ap.parse_args(argv)
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

    from mlflow import MlflowClient

    client = MlflowClient()
    if args.command == "find":
        result = find(client, args.key)
    else:
        result = finalize(
            client, args.run_id, args.key, args.dag_run_id, args.git_ref, args.outcome, args.lock
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
