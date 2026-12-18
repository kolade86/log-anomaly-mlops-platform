"""The training lifecycle: committed code -> DVC stages -> gates -> registry.

    resolve_ref -> check_already_done -> split -> parse -> features -> train
        -> register -> summary

- Every task clones the public repository at the commit `resolve_ref` pinned
  (from the `git_ref` param), so only committed, pushed code runs.
- Tasks share no filesystem: data moves through the object store, and the
  dvc.lock moves from task to task as an XCom.
- Schedule and default ref come from the environment: PIPELINE_SCHEDULE (a cron
  string; unset means triggered only, as on kind and EKS) and PIPELINE_GIT_REF
  (default "main"). Compose sets a 15-minute schedule; an unchanged commit and
  data version then skips at `check_already_done`, so only new data or code
  trains (continuous training).
- One run at a time (`max_active_runs=1`), and `train` holds the single slot
  of the `training` pool.
- Idempotent: a run whose key (commit + data + params + force flags) MLflow
  already shows as processed skips everything after `check_already_done`.
- A gate rejection is an outcome, not a failure: `register` succeeds for
  registered, rejected and already registered.
- Retries (2, exponential backoff) only on the tasks whose failures are
  transient (clone, DVC pull/push, MLflow), and only at the Airflow level (one
  retry layer). `register` (the gates) and `summary` are never retried;
  `register` retries only its own clone and MLflow tagging, in process. A
  failure retrying can't fix (pipeline.PermanentError, e.g. DVC can't decide
  whether a stage must run) fails the task at once.

All the logic is in log_anomaly.orchestration.pipeline (plain Python, tested in
CI); this file only wires it into Airflow. Settings come from the Airflow
connection `objectstore` and the variables `mlflow_tracking_uri`,
`pipeline_repo_url` (environment variables in compose.yaml).
"""

from __future__ import annotations

import logging
import os
from datetime import datetime, timedelta
from pathlib import Path

from airflow.sdk import Connection, Param, TriggerRule, Variable, dag, get_current_context, task
from airflow.sdk.exceptions import AirflowFailException

from log_anomaly.orchestration import pipeline

log = logging.getLogger(__name__)

WORKSPACE_ROOT = Path("/opt/airflow/workspaces")
PIPELINE_VENV_BIN = Path("/opt/airflow/pipeline-venv/bin")
TRANSIENT = {
    "retries": 2,
    "retry_delay": timedelta(seconds=20),
    "retry_exponential_backoff": True,
    "max_retry_delay": timedelta(minutes=5),
}
NO_RETRY = {"retries": 0}
SCHEDULE = os.environ.get("PIPELINE_SCHEDULE") or None
DEFAULT_REF = os.environ.get("PIPELINE_GIT_REF") or "main"


def on_failure(context) -> None:
    ti = context["ti"]
    log.error(
        "task %s failed (try %s of %s) in run %s: %s",
        ti.task_id,
        ti.try_number,
        ti.max_tries + 1,
        ti.run_id,
        context.get("exception"),
    )


def settings() -> pipeline.Settings:
    conn = Connection.get("objectstore")
    extra = conn.extra_dejson
    return pipeline.Settings(
        repo_url=Variable.get("pipeline_repo_url"),
        workspace_root=WORKSPACE_ROOT,
        venv_bin=PIPELINE_VENV_BIN,
        mlflow_uri=Variable.get("mlflow_tracking_uri"),
        # compose and kind: an endpoint and keys; EKS: neither (Pod Identity), and
        # extra.dvc_url names the account's DVC bucket
        s3_endpoint=extra.get("endpoint_url"),
        s3_access_key=conn.login or None,
        s3_secret_key=conn.password or None,
        region=extra.get("region_name", "us-east-1"),
        dvc_url=extra.get("dvc_url"),
    )


@dag(
    dag_id="log_anomaly_training",
    schedule=SCHEDULE,
    start_date=datetime(2026, 12, 1),
    catchup=False,
    max_active_runs=1,
    params={
        "git_ref": Param(DEFAULT_REF, type="string", description="branch, tag or commit to train"),
        "force_train": Param(
            False, type="boolean", description="run the train stage even if DVC says it's current"
        ),
        "force_all": Param(
            False,
            type="boolean",
            description="run every stage even if DVC says it's current and its outputs are in "
            "the DVC remote (a new account doesn't need it: its empty bucket runs them)",
        ),
    },
    default_args={"on_failure_callback": on_failure, **NO_RETRY},
    tags=["training"],
    doc_md=__doc__,
)
def log_anomaly_training():
    @task(**TRANSIENT)
    def resolve_ref(params=None) -> dict:
        resolved = pipeline.resolve_ref(
            settings(), params["git_ref"], params["force_train"], params.get("force_all", False)
        )
        log.info("git_ref %s -> commit %s, key %s", params["git_ref"], resolved["git_sha"],
                 resolved["key"])  # fmt: skip
        return resolved

    @task.short_circuit(ignore_downstream_trigger_rules=False, **TRANSIENT)
    def check_already_done(resolved: dict) -> bool:
        found = pipeline.find_processed(settings(), resolved["key"])
        if found:
            get_current_context()["ti"].xcom_push(key="already", value=found)
            log.info("already processed: %s (run %s)", found["outcome"], found["run_id"])
            return False
        log.info("key %s not processed yet", resolved["key"])
        return True

    def stage_task(stage: str, **kwargs):
        @task(task_id=stage, **TRANSIENT, **kwargs)
        def run(resolved: dict, previous: dict | None = None) -> dict:
            lock = previous["lock"] if previous else resolved["lock"]
            force = pipeline.forced_by(
                stage, resolved["force_train"], resolved.get("force_all", False)
            )
            tags = None
            if stage == "train":
                tags = {
                    "pipeline_key": resolved["key"],
                    "airflow_dag_run_id": get_current_context()["run_id"],
                    "git_ref": resolved["git_ref"],
                }
            try:
                result = pipeline.run_stage(
                    settings(), resolved["git_sha"], stage, lock, force, tags
                )
            except pipeline.PermanentError as exc:
                raise AirflowFailException(str(exc)) from exc  # no retry: it can't help
            log.info("stage %s: %s in %s s", stage, result["status"], result["seconds"])
            return result

        return run

    @task(**NO_RETRY)
    def register(resolved: dict, train: dict) -> dict:
        ctx = get_current_context()
        outcome = pipeline.register(
            settings(), resolved["git_sha"], train, resolved["key"], ctx["run_id"],
            resolved["git_ref"],
        )  # fmt: skip
        log.info("outcome: %s", outcome["message"])
        return outcome

    @task(trigger_rule=TriggerRule.NONE_FAILED, **NO_RETRY)
    def summary() -> str:
        ti = get_current_context()["ti"]
        resolved = ti.xcom_pull(task_ids="resolve_ref")
        already = ti.xcom_pull(task_ids="check_already_done", key="already")
        stages = [ti.xcom_pull(task_ids=s) for s in pipeline.STAGES]
        outcome = ti.xcom_pull(task_ids="register")
        line = pipeline.summary_line(resolved, stages, outcome, already)
        log.info("SUMMARY: %s", line)
        ti.update_dagrun_note(line)
        return line

    resolved = resolve_ref()
    gate = check_already_done(resolved)
    split = stage_task("split")(resolved)
    parse = stage_task("parse")(resolved, split)
    features = stage_task("features")(resolved, parse)
    train = stage_task("train", pool="training")(resolved, features)
    registered = register(resolved, train)
    gate >> split
    registered >> summary()


log_anomaly_training()
