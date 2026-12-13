"""Registration and promotion against a local sqlite MLflow (no network, no Docker)."""

import importlib.util
import json

import mlflow
import pytest
from mlflow import MlflowClient

from conftest import ROOT, TRAIN_PARAMS
from log_anomaly.parsing.templates import Parser
from log_anomaly.registry import register as reg
from log_anomaly.registry.gates import GateSettings
from log_anomaly.training import train
from test_serving_model import assert_no_pickle

spec = importlib.util.spec_from_file_location("promote", ROOT / "scripts" / "promote.py")
promote = importlib.util.module_from_spec(spec)
spec.loader.exec_module(promote)

LENIENT = GateSettings(min_heldout_f1=0.0, max_heldout_fpr=1.0)
HELDOUT_MD5 = "b" * 32


def no_rescore(uri, threshold):
    raise AssertionError(f"unexpected re-score of {uri}")


def yes(_prompt):
    return True


def no(_prompt):
    return False


@pytest.fixture
def registry(project, tmp_path, monkeypatch):
    """A sqlite tracking + registry store, and a function that logs a training run."""
    uri = f"sqlite:///{(tmp_path / 'mlflow.db').as_posix()}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    monkeypatch.setenv("MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR", "false")
    mlflow.set_tracking_uri(uri)
    mlflow.create_experiment(train.EXPERIMENT, artifact_location=(tmp_path / "mlart").as_uri())
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    result = train.train_and_evaluate(data, TRAIN_PARAMS)
    parser_dir = project / "artifacts/parser"
    good = {
        "git_sha": "0123456789abcdef0123456789abcdef01234567",
        "git_dirty": "false",
        "dvc_md5_features_train": "a" * 32,
        "dvc_md5_features_heldout": HELDOUT_MD5,
        "dvc_md5_parser": "p" * 32 + ".dir",
        "parser_version": Parser.load(parser_dir).version,
        "run_kind": "train",
    }
    params = {"masks": [], "sim_th": 0.5, "depth": 4, "max_children": 100}

    def log(**tags):
        return train.log_run(result, data, parser_dir, params, {**good, **tags}, "train")

    yield MlflowClient(uri), log
    mlflow.set_tracking_uri(None)


def do_register(client, run_id, settings=LENIENT, rescore=no_rescore):
    lines = []
    code = reg.register(client, run_id, settings, rescore, HELDOUT_MD5, out=lines.append)
    return code, "\n".join(lines)


def test_registration_creates_a_challenger_with_lineage(registry, tmp_path):
    client, log = registry
    run_id = log()
    assert reg.latest_train_run(client) == run_id
    code, text = do_register(client, run_id)
    assert code == 0 and "registered log-anomaly-detector v1, alias challenger" in text
    assert "[pass] champion: no champion: quality gate only" in text

    mv = client.get_model_version_by_alias(reg.MODEL_NAME, "challenger")
    assert str(mv.version) == "1" and mv.run_id == run_id
    for tag in ("git_sha", "dvc_md5_features_train", "dvc_md5_features_heldout",
                "dvc_md5_parser", "parser_version", "feature_columns_sha256", "threshold",
                "git_dirty", "run_id", "heldout_f1", "heldout_fpr"):  # fmt: skip
        assert mv.tags.get(tag), tag
    assert {k: mv.tags[k] for k in mv.tags if k.startswith("gate_")} == {
        "gate_quality": "pass",
        "gate_champion": "pass",
        "gate_reproducibility": "pass",
        "gate_lineage": "pass",
        "gate_result": "pass",
        "gate_champion_path": "none",
    }
    assert "Commit 0123456" in mv.description and run_id in mv.description

    run = client.get_run(run_id)
    assert run.data.tags["gate_result"] == "pass"
    report = json.loads(mlflow.artifacts.load_text(f"runs:/{run_id}/{reg.REPORT_PATH}"))
    assert report["result"] == "pass" and set(report["gates"]) == {
        "quality", "champion", "reproducibility", "lineage"}  # fmt: skip

    # the registered model, as served, contains no pickle and loads
    local = mlflow.artifacts.download_artifacts(
        f"models:/{reg.MODEL_NAME}/1", dst_path=str(tmp_path / "dl")
    )
    assert_no_pickle(local)
    mlflow.pyfunc.load_model(f"models:/{reg.MODEL_NAME}@challenger")


def test_the_model_description_names_the_reconciler_and_replaces_an_older_one(registry):
    client, log = registry
    client.create_registered_model(
        reg.MODEL_NAME, description="`champion` = promoted by a person (scripts/promote.py)."
    )
    code, _ = do_register(client, log())
    assert code == 0
    description = client.get_registered_model(reg.MODEL_NAME).description
    assert description == reg.MODEL_DESCRIPTION
    assert "reconciler" in description and "Compose" in description


def test_a_failed_gate_creates_nothing(registry):
    client, log = registry
    run_id = log(git_dirty="true")
    code, text = do_register(client, run_id)
    assert code == 1
    assert "[fail] reproducibility: the run was trained from uncommitted changes" in text
    assert "NOT registered: failed reproducibility" in text
    assert client.search_registered_models() == []
    assert client.get_run(run_id).data.tags["gate_reproducibility"] == "fail"
    report = json.loads(mlflow.artifacts.load_text(f"runs:/{run_id}/{reg.REPORT_PATH}"))
    assert report["result"] == "fail"


def test_the_quality_gate_shows_the_shortfall(registry):
    client, log = registry
    run_id = log()
    code, text = do_register(client, run_id, GateSettings(min_heldout_f1=1.5))
    assert code == 1 and "short by" in text and "failed quality" in text


def test_registering_the_same_run_twice_creates_one_version(registry):
    client, log = registry
    run_id = log()
    assert do_register(client, run_id)[0] == 0
    code, text = do_register(client, run_id)
    assert code == 0 and "already registered as log-anomaly-detector v1" in text
    assert len(client.search_model_versions(f"name = '{reg.MODEL_NAME}'")) == 1


def test_a_run_without_a_model_is_an_error(registry, project):
    client, _ = registry
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    result = train.train_and_evaluate(data, TRAIN_PARAMS)
    params = {"masks": [], "sim_th": 0.5, "depth": 4, "max_children": 100}
    run_id = train.log_run(result, data, project / "artifacts/parser", params, {}, "s", False)
    with pytest.raises(reg.RegistrationError, match="no logged model"):
        do_register(client, run_id)


def test_champion_on_the_same_benchmark_compares_logged_metrics(registry):
    client, log = registry
    do_register(client, log())
    assert promote.promote(client, "1", yes, out=lambda _: None) == 0
    code, text = do_register(client, log())  # same data, same params: a tie
    assert code == 0, text
    assert "compared on logged metrics: same benchmark" in text and "a tie, which passes" in text
    assert str(client.get_model_version_by_alias(reg.MODEL_NAME, "challenger").version) == "2"
    assert str(client.get_model_version_by_alias(reg.MODEL_NAME, "champion").version) == "1"
    assert client.get_model_version(reg.MODEL_NAME, "2").tags["gate_champion_path"] == (
        "logged metrics"
    )


def test_champion_on_another_benchmark_is_rescored(registry):
    client, log = registry
    do_register(client, log(dvc_md5_features_heldout="0" * 32))  # an older benchmark
    promote.promote(client, "1", yes, out=lambda _: None)
    calls = []

    def rescore(uri, threshold):
        calls.append((uri, threshold))
        return 0.0  # the champion's F1 on the current held-out lines

    code, text = do_register(client, log(), rescore=rescore)
    assert code == 0, text
    assert [uri for uri, _ in calls] == [f"models:/{reg.MODEL_NAME}/1"]  # candidate: logged F1
    assert "compared on re-scored: different benchmark or parser" in text
    assert client.get_model_version(reg.MODEL_NAME, "2").tags["gate_champion_path"] == "re-scored"


def test_rescoring_both_when_the_candidate_is_not_on_the_current_benchmark(registry):
    client, log = registry
    do_register(client, log(parser_version="old"))
    promote.promote(client, "1", yes, out=lambda _: None)
    candidate = client.get_run(log(dvc_md5_features_heldout="9" * 32))
    champion = client.get_model_version(reg.MODEL_NAME, "1")
    scores = {f"models:/{reg.MODEL_NAME}/1": 0.7, f"runs:/{candidate.info.run_id}/model": 0.6}
    score = reg.champion_score(client, candidate, champion, lambda u, t: scores[u], HELDOUT_MD5)
    assert (score.champion_f1, score.candidate_f1, score.path) == (0.7, 0.6, "re-scored")
    assert "both re-scored" in score.note


# promotion


def test_promote_moves_champion_and_records_the_previous_one(registry):
    client, log = registry
    do_register(client, log())
    do_register(client, log())
    out = []
    assert promote.promote(client, "1", yes, out=out.append) == 0
    assert "champion (none)" in out[0]  # the side-by-side table
    v1 = client.get_model_version(reg.MODEL_NAME, "1")
    assert v1.tags["previous_champion"] == "none" and v1.aliases == ["champion"]
    # v2 is the challenger; promoting it clears the challenger alias
    assert promote.promote(client, "2", yes, out=out.append) == 0
    v2 = client.get_model_version(reg.MODEL_NAME, "2")
    assert v2.tags["previous_champion"] == "1" and v2.aliases == ["champion"]
    assert reg.alias_version(client, "challenger") is None
    assert promote.promote(client, "2", yes, out=out.append) == 0  # already champion: no-op


def test_promote_needs_confirmation(registry):
    client, log = registry
    do_register(client, log())
    assert promote.promote(client, "1", no, out=lambda _: None) == 1
    assert reg.alias_version(client, "champion") is None


def test_rollback_restores_the_previous_champion(registry):
    client, log = registry
    do_register(client, log())
    do_register(client, log())
    promote.promote(client, "1", yes, out=lambda _: None)
    promote.promote(client, "2", yes, out=lambda _: None)
    assert promote.rollback(client, no, out=lambda _: None) == 1  # declined: unchanged
    assert str(reg.alias_version(client, "champion").version) == "2"
    out = []
    assert promote.rollback(client, yes, out=out.append) == 0
    assert str(reg.alias_version(client, "champion").version) == "1"
    assert "rolled back from v2" in out[-1]
    assert promote.rollback(client, yes, out=out.append) == 1  # v1 had no previous champion
    assert "no previous_champion" in out[-1]


def test_promoting_a_version_that_failed_the_gates_is_refused(registry):
    client, log = registry
    do_register(client, log())
    client.set_model_version_tag(reg.MODEL_NAME, "1", "gate_result", "fail")
    out = []
    assert promote.promote(client, "1", yes, out=out.append) == 1
    assert "didn't pass the gates" in out[0]
    assert reg.alias_version(client, "champion") is None


def test_the_confirmation_cannot_be_skipped(capsys):
    with pytest.raises(SystemExit) as exc:
        promote.main(["--version", "1", "--yes"])
    assert exc.value.code == 2  # argparse: unrecognized argument
    assert "unrecognized arguments: --yes" in capsys.readouterr().err
