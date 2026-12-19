"""DAG integrity: run inside the Airflow image (CI job "dag-integrity").

    docker run --rm -v "$PWD/tests/dags:/opt/airflow/tests-dags:ro" log-anomaly/airflow:3.4.0 \\
      bash -c "pip install -q pytest==9.2.0 && python -m pytest -q -p no:cacheprovider \\
               /opt/airflow/tests-dags"

Checks the DAG the image ships (/opt/airflow/dags). Skipped where Airflow isn't
installed (the plain-Python CI job).
"""

import subprocess
import sys
from datetime import timedelta
from pathlib import Path

import pytest

pytest.importorskip("airflow")

from airflow.configuration import conf  # noqa: E402
from airflow.dag_processing.dagbag import DagBag  # noqa: E402

DAG_ID = "log_anomaly_training"
DAGS = Path(conf.get("core", "dags_folder"))
TRANSIENT = {"resolve_ref", "check_already_done", "split", "parse", "features", "train"}
NEVER_RETRIED = {"register", "summary"}
EDGES = {
    ("resolve_ref", "check_already_done"),
    ("check_already_done", "split"),
    ("split", "parse"),
    ("parse", "features"),
    ("features", "train"),
    ("train", "register"),
    ("register", "summary"),
    # every task after it reads the pinned commit from resolve_ref
    *{("resolve_ref", t) for t in ("split", "parse", "features", "train", "register")},
}
HEAVY = ("mlflow", "pandas", "sklearn", "skops", "dvc", "pyarrow", "matplotlib")


@pytest.fixture(scope="module")
def dagbag():
    return DagBag(dag_folder=str(DAGS))  # the image sets load_examples off


@pytest.fixture(scope="module")
def dag(dagbag):
    return dagbag.dags[DAG_ID]  # get_dag() would query the metadata database


def test_no_import_errors(dagbag):
    assert dagbag.import_errors == {}
    assert DAG_ID in dagbag.dag_ids


def test_tasks_and_dependencies(dag):
    assert set(dag.task_ids) == TRANSIENT | NEVER_RETRIED
    edges = {(t.task_id, d) for t in dag.tasks for d in t.downstream_task_ids}
    assert edges == EDGES


def test_one_run_at_a_time_manual_trigger_only(dag):
    assert dag.max_active_runs == 1
    assert dag.schedule is None  # no PIPELINE_SCHEDULE here: as on kind and EKS
    assert dag.catchup is False
    assert dag.params["git_ref"] == "main"
    assert dag.params["force_train"] is False
    assert dag.params["force_all"] is False


def test_the_schedule_and_default_ref_come_from_the_environment(monkeypatch):
    # Compose sets both (continuous training); kind and EKS set neither
    monkeypatch.setenv("PIPELINE_SCHEDULE", "*/15 * * * *")
    monkeypatch.setenv("PIPELINE_GIT_REF", "feat/x")
    scheduled = DagBag(dag_folder=str(DAGS)).dags[DAG_ID]
    assert scheduled.schedule == "*/15 * * * *"
    assert scheduled.params["git_ref"] == "feat/x"
    assert scheduled.catchup is False and scheduled.max_active_runs == 1


def test_retries_only_on_transient_tasks(dag):
    for task in dag.tasks:
        if task.task_id in TRANSIENT:
            assert task.retries == 2, task.task_id
            assert task.retry_exponential_backoff, task.task_id
            assert task.retry_delay == timedelta(seconds=20), task.task_id
        else:
            assert task.retries == 0, task.task_id  # the gates are never retried
        assert task.on_failure_callback, task.task_id


def test_train_uses_the_training_pool_and_summary_always_reports(dag):
    assert dag.get_task("train").pool == "training"
    assert {t.pool for t in dag.tasks if t.task_id != "train"} == {"default_pool"}
    assert dag.get_task("summary").trigger_rule == "none_failed"


def test_no_heavy_imports_at_parse_time():
    """Parsing the DAG must not import the pipeline's heavy libraries."""
    code = (
        "import runpy, sys\n"
        "import airflow.sdk\n"
        "before = set(sys.modules)\n"
        f"runpy.run_path({str(DAGS / (DAG_ID + '.py'))!r})\n"
        "print('\\n'.join(sorted(set(sys.modules) - before)))\n"
    )
    out = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=True)
    new = out.stdout.split()
    heavy = [m for m in new if m.split(".")[0] in HEAVY]
    assert heavy == []
    assert not [m for m in new if m.startswith(("log_anomaly.training", "log_anomaly.registry"))]
    assert "log_anomaly.orchestration.pipeline" in new
