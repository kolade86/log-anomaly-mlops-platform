"""The DAG's MLflow calls, run in the pipeline virtualenv (Airflow's has no MLflow).

    python -m log_anomaly.orchestration.mlflow_ops find --key <key>
    python -m log_anomaly.orchestration.mlflow_ops supersede --run-id <id> --key <key> \\
        --dag-run-id <id>
    python -m log_anomaly.orchestration.mlflow_ops finalize --run-id <id> --key <key> \\
        --dag-run-id <id> --git-ref <ref> --outcome <outcome> --lock <path to dvc.lock>

`find` prints the newest training run already processed for the key as JSON,
or {}. train.py tags every pipeline run with the key when the run is created,
so `find` doesn't depend on `finalize`: a run counts as processed if
`finalize` recorded its outcome, if it has a registered version, or if the
gates rejected it (`gate_result=fail`). Superseded runs never count.
`supersede` retires the runs that earlier tries of the same DAG run's train
task logged: each is marked FAILED and tagged `superseded=true` and
`superseded_by=<the replacing run ID>`.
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

# light imports: no pandas or scikit-learn
from log_anomaly.registry.register import EXPERIMENT, version_for_run

LOCK_ARTIFACT = "pipeline"


def _runs(client, filter_string: str) -> list:
    exp = client.get_experiment_by_name(EXPERIMENT)
    if exp is None:
        return []
    return client.search_runs(
        [exp.experiment_id], filter_string=filter_string, order_by=["attributes.start_time DESC"]
    )


def processed_outcome(client, run) -> str | None:
    """How the pipeline already processed this run, or None if it didn't."""
    tags = run.data.tags
    if tags.get("superseded") == "true":
        return None
    if tags.get("pipeline_outcome") in PROCESSED:
        return tags["pipeline_outcome"]
    # finalize may have failed after the gates ran: the registry and the gate tags tell
    if version_for_run(client, run.info.run_id) is not None:
        return "registered"
    if tags.get("gate_result") == "fail":
        return "rejected"
    return None


def find(client, key: str) -> dict:
    for run in _runs(client, f"tags.pipeline_key = '{key}'"):
        outcome = processed_outcome(client, run)
        if outcome is not None:
            return {
                "run_id": run.info.run_id,
                "outcome": outcome,
                "dag_run_id": run.data.tags.get("airflow_dag_run_id"),
            }
    return {}


def supersede(client, run_id: str, key: str, dag_run_id: str) -> dict:
    """Retire runs an earlier try of this DAG run's train task logged."""
    retired = []
    query = f"tags.pipeline_key = '{key}' and tags.airflow_dag_run_id = '{dag_run_id}'"
    for run in _runs(client, query):
        old = run.info.run_id
        if old == run_id or run.data.tags.get("superseded") == "true":
            continue
        if version_for_run(client, old) is not None:
            continue  # never retire a registered model's run
        client.set_terminated(old, "FAILED")
        client.set_tag(old, "superseded", "true")
        client.set_tag(old, "superseded_by", run_id)
        retired.append(old)
    return {"run_id": run_id, "superseded": retired}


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
    r = sub.add_parser("supersede")
    for name in ("--run-id", "--key", "--dag-run-id"):
        r.add_argument(name, required=True)
    z = sub.add_parser("finalize")
    for name in ("--run-id", "--key", "--dag-run-id", "--git-ref", "--outcome", "--lock"):
        z.add_argument(name, required=True)
    args = ap.parse_args(argv)
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

    from mlflow import MlflowClient

    client = MlflowClient()
    if args.command == "find":
        result = find(client, args.key)
    elif args.command == "supersede":
        result = supersede(client, args.run_id, args.key, args.dag_run_id)
    else:
        result = finalize(
            client, args.run_id, args.key, args.dag_run_id, args.git_ref, args.outcome, args.lock
        )
    print(json.dumps(result))


if __name__ == "__main__":
    main()
