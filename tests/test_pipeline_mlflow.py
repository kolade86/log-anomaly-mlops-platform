"""The DAG's MLflow side (idempotency, superseded runs) against a local sqlite MLflow."""

# ruff: noqa: F811  (tests take the imported `registry` fixture as an argument)

import json
import sys
from pathlib import Path

import pytest

from log_anomaly.orchestration import mlflow_ops, pipeline
from log_anomaly.orchestration.pipeline import Settings, Workspace
from log_anomaly.training import train
from test_registry import do_register, registry  # noqa: F401  (the fixture)

KEY = "a5bffbf623a9c754"
DAG_RUN = "manual__2026-12-10"


def pipeline_run_tags(monkeypatch, key=KEY, dag_run=DAG_RUN) -> dict:
    """The tags train.py gives a run when the DAG starts the train stage."""
    tags = {"pipeline_key": key, "airflow_dag_run_id": dag_run, "git_ref": "main"}
    monkeypatch.setenv(train.RUN_TAGS_ENV, json.dumps(tags))
    return train.pipeline_tags()


def find_cli(capsys, key=KEY) -> dict:
    """`find` as check_already_done runs it (the CLI, last stdout line)."""
    capsys.readouterr()
    mlflow_ops.main(["find", "--key", key])
    return json.loads(capsys.readouterr().out.strip().splitlines()[-1])


# train-time tags


def test_pipeline_tags_come_from_the_environment():
    given = {"pipeline_key": KEY, "airflow_dag_run_id": DAG_RUN, "git_ref": "main", "x": "y"}
    tags = train.pipeline_tags({train.RUN_TAGS_ENV: json.dumps(given)})
    assert tags == {"pipeline_key": KEY, "airflow_dag_run_id": DAG_RUN, "git_ref": "main"}
    assert train.pipeline_tags({}) == {}  # outside the DAG: no pipeline tags
    assert train.RUN_TAGS_ENV == pipeline.RUN_TAGS_ENV


def test_the_train_stage_gets_the_tags(tmp_path):
    s = Settings("unused", tmp_path, Path(sys.executable).parent, "", "", "k", "s")
    ws = Workspace(tmp_path, s)
    code = f"import os; print(os.environ['{pipeline.RUN_TAGS_ENV}'])"
    _, out = ws.run([sys.executable, "-c", code], extra_env={pipeline.RUN_TAGS_ENV: '{"a": 1}'})
    assert '{"a": 1}' in out


def test_the_run_carries_the_key_from_creation(registry, monkeypatch):
    client, log = registry
    run_id = log(**pipeline_run_tags(monkeypatch))
    tags = client.get_run(run_id).data.tags
    assert tags["pipeline_key"] == KEY and tags["airflow_dag_run_id"] == DAG_RUN
    assert "pipeline_outcome" not in tags  # only finalize sets that


# idempotency without finalize


def test_not_processed_until_the_gates_ran(registry, monkeypatch, capsys):
    _, log = registry
    log(**pipeline_run_tags(monkeypatch))  # trained, register never ran
    assert find_cli(capsys) == {}


def test_registered_but_final_tagging_failed_skips_the_next_trigger(
    registry,
    monkeypatch,
    capsys,
):
    client, log = registry
    # first trigger: train tags the run with the key, register registers it,
    # then finalize fails (it never ran), so the run has no pipeline_outcome
    run_id = log(**pipeline_run_tags(monkeypatch))
    code, _ = do_register(client, run_id)
    assert code == 0
    assert "pipeline_outcome" not in client.get_run(run_id).data.tags

    # second trigger, same key: check_already_done finds the registered version
    found = find_cli(capsys)
    assert found == {"run_id": run_id, "outcome": "registered", "dag_run_id": DAG_RUN}
    resolved = {"git_sha": "0" * 40, "git_ref": "main", "data_version": "0b061023", "key": KEY}
    line = pipeline.summary_line(resolved, [], None, found)
    assert line.endswith(f"already processed: registered (run {run_id[:8]})")
    # another key is unaffected
    assert find_cli(capsys, key="ffffffffffffffff") == {}


def test_rejected_but_final_tagging_failed_counts_as_processed(
    registry,
    monkeypatch,
):
    client, log = registry
    run_id = log(**pipeline_run_tags(monkeypatch), git_dirty="true")  # fails reproducibility
    code, _ = do_register(client, run_id)
    assert code == 1
    assert mlflow_ops.find(client, KEY)["outcome"] == "rejected"


# a retried train task


def test_a_retried_train_supersedes_the_earlier_try(registry, monkeypatch):
    client, log = registry
    tags = pipeline_run_tags(monkeypatch)
    first = log(**tags)  # try 1 logged its run, then the task failed
    second = log(**tags)  # try 2
    other = log(**pipeline_run_tags(monkeypatch, dag_run="another-dag-run"))

    result = mlflow_ops.supersede(client, second, KEY, DAG_RUN)
    assert result == {"run_id": second, "superseded": [first]}
    old = client.get_run(first)
    assert old.info.status == "FAILED"
    assert old.data.tags["superseded"] == "true" and old.data.tags["superseded_by"] == second
    for keep in (second, other):  # this try, and another DAG run's run: untouched
        run = client.get_run(keep)
        assert run.info.status == "FINISHED" and "superseded" not in run.data.tags
    # repeating it is harmless (register retries its MLflow calls)
    assert mlflow_ops.supersede(client, second, KEY, DAG_RUN)["superseded"] == []

    # a superseded run never counts as processed, even if it was gated
    client.set_tag(first, "gate_result", "fail")
    assert mlflow_ops.find(client, KEY) == {}
    do_register(client, second)
    assert mlflow_ops.find(client, KEY)["run_id"] == second


def test_a_registered_run_is_never_superseded(registry, monkeypatch):
    client, log = registry
    tags = pipeline_run_tags(monkeypatch)
    first = log(**tags)
    do_register(client, first)
    second = log(**tags)
    assert mlflow_ops.supersede(client, second, KEY, DAG_RUN)["superseded"] == []
    assert client.get_run(first).info.status == "FINISHED"


def test_register_supersedes_before_it_gates(tmp_path, monkeypatch):
    calls = []

    def fake_ops(_settings, *args):
        calls.append(args[0])
        return {"superseded": ["old"]}

    def no_workspace(*_a, **_k):
        raise RuntimeError("stop before the clone")

    monkeypatch.setattr(pipeline, "_mlflow_ops", fake_ops)
    monkeypatch.setattr(pipeline, "workspace", no_workspace)
    train_result = {"status": "ran", "run_id": "new", "lock": "lock"}
    s = Settings("unused", tmp_path, Path(sys.executable).parent, "", "", "k", "s")
    with pytest.raises(RuntimeError):
        pipeline.register(s, "0" * 40, train_result, KEY, DAG_RUN, "main")
    assert calls == ["supersede"]
