import json
import math
from datetime import datetime, timedelta
from pathlib import Path

import mlflow
import numpy as np
import pandas as pd
import pytest
from mlflow.tracking import MlflowClient

from conftest import TRAIN_PARAMS, cli_args, synthetic_features
from log_anomaly.parsing.templates import Parser
from log_anomaly.training import train
from log_anomaly.training.evaluate import choose_threshold, evaluate, threshold_for_alert_rate


def test_threshold_from_quantile():
    scores = np.arange(100, dtype=float)  # 0..99
    c = choose_threshold(scores, 0.05)
    assert c["quantile"] == pytest.approx(94.05) and c["next_score"] == 95.0
    assert c["threshold"] == pytest.approx(94.525)  # the midpoint
    assert int(np.sum(scores > c["threshold"])) == 5
    assert threshold_for_alert_rate(scores, 0.05) == c["threshold"]
    with pytest.raises(ValueError):
        threshold_for_alert_rate(scores, 0)
    with pytest.raises(ValueError):
        threshold_for_alert_rate(np.array([]), 0.1)


def _tied_scores(n=5000, distinct=40, seed=0):
    """Scores like Isolation Forest's: identical blocks get identical scores."""
    rng = np.random.default_rng(seed)
    return rng.choice(rng.uniform(0.3, 0.8, distinct), size=n)


@pytest.mark.parametrize("rate", [0.03, 0.1, 0.25])
def test_no_score_can_sit_on_the_threshold(rate):
    scores = _tied_scores()
    c = choose_threshold(scores, rate)
    t, q, nxt = c["threshold"], c["quantile"], c["next_score"]
    assert q < t < nxt and not np.any(scores == t)
    assert not np.any((scores > q) & (scores < nxt))  # nothing between: no score near t
    np.testing.assert_array_equal(scores > t, scores > q)  # the same blocks flagged
    assert c["tied_at_quantile"] == int(np.sum(scores == q)) > 0  # the old tie, counted


@pytest.mark.parametrize("rate", [0.01, 0.03, 0.1])
def test_the_alert_rate_stays_on_target(rate):
    scores = np.random.default_rng(1).uniform(0, 1, 10_000)  # no ties
    assert abs(np.mean(scores > threshold_for_alert_rate(scores, rate)) - rate) <= 1e-4
    tied = _tied_scores(n=20_000, distinct=2_000)  # ties: as the quantile rule would
    c = choose_threshold(tied, rate)
    assert np.mean(tied > c["threshold"]) == np.mean(tied > c["quantile"])
    assert abs(np.mean(tied > c["threshold"]) - rate) <= 0.002


def test_the_threshold_stays_at_the_quantile_when_there_is_nowhere_to_go():
    q = 0.5
    adjacent = np.array([0.1, q, np.nextafter(q, 1.0)])  # nothing between the two
    assert choose_threshold(adjacent, 0.5)["threshold"] == q
    top_tied = choose_threshold(np.array([0.2, 0.7, 0.7, 0.7]), 0.25)  # a very weak model
    assert top_tied["threshold"] == 0.7 and top_tied["next_score"] is None  # flags nothing


def test_metrics_on_a_known_example():
    labels = np.array([1, 1, 0, 0, 0, 0, 1, 0])
    scores = np.array([0.9, 0.8, 0.7, 0.1, 0.2, 0.3, 0.4, 0.6])
    m = evaluate(labels, scores, threshold=0.5)  # flags 0.9, 0.8, 0.7, 0.6
    assert (m["tp"], m["fp"], m["fn"], m["tn"]) == (2, 2, 1, 3)
    assert m["precision"] == pytest.approx(0.5)
    assert m["recall"] == pytest.approx(2 / 3)
    assert m["f1"] == pytest.approx(2 * 0.5 * (2 / 3) / (0.5 + 2 / 3))
    assert m["fpr"] == pytest.approx(0.4)
    assert m["alert_rate"] == pytest.approx(0.5)
    assert m["roc_auc"] == pytest.approx(13 / 15)  # 13 of 15 anomaly-normal pairs ordered right
    assert 0 < m["average_precision"] <= 1
    assert math.isnan(evaluate(np.zeros(3), np.ones(3), 0.5)["roc_auc"])


def test_validation_is_the_latest_blocks():
    blocks = pd.DataFrame(
        {
            "block_id": [f"blk_{i}" for i in range(20)],
            "first_seen": [f"2008-11-09 10:{59 - i:02d}:00" for i in range(20)],  # reversed
        }
    )
    fit_ids, val_ids = train.split_by_time(blocks, 0.10)
    assert not fit_ids & val_ids and len(fit_ids | val_ids) == 20
    assert val_ids == {"blk_0", "blk_1"}  # the two latest first-seen times


def test_training_is_deterministic(project):
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    a = train.train_and_evaluate(data, TRAIN_PARAMS)
    b = train.train_and_evaluate(data, TRAIN_PARAMS)
    assert json.dumps(a.metrics) == json.dumps(b.metrics)
    np.testing.assert_array_equal(a.val_scores, b.val_scores)
    assert a.metrics["rows"] == {"fit": 270, "validation": 30, "heldout": 120}


def test_the_trained_threshold_is_off_every_validation_score(project):
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    r = train.train_and_evaluate(data, TRAIN_PARAMS)
    c = r.metrics["threshold_choice"]
    assert r.threshold == r.metrics["threshold"] == c["threshold"]
    assert c["quantile"] < r.threshold < c["next_score"]
    assert r.threshold not in set(r.val_scores.tolist())
    assert set(c) == {"threshold", "quantile", "next_score", "tied_at_quantile"}


def publish_ct(project, fitted_parser, n=60):
    """Write a CT slice's features and add its blocks to blocks.csv (newest first-seen)."""
    ct = synthetic_features(fitted_parser.parser, n, seed=3, prefix="3")
    ct.to_parquet(project / "data/features/ct.parquet", index=False)
    blocks_csv = project / "data/splits/blocks.csv"
    blocks = pd.read_csv(blocks_csv, dtype="str")
    t0 = datetime(2008, 11, 10)
    extra = pd.DataFrame(
        {
            "block_id": ct["block_id"],
            "first_seen": [str(t0 + timedelta(minutes=i)) for i in range(n)],
            "label": "",
            "split": "ct",
        }
    )
    pd.concat([blocks, extra]).to_csv(blocks_csv, index=False)
    return ct


def test_an_unpublished_ct_slice_changes_nothing(project, fitted_parser):
    before = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    empty = synthetic_features(fitted_parser.parser, 0, seed=3, prefix="3")
    empty.to_parquet(project / "data/features/ct.parquet", index=False)
    after = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    pd.testing.assert_frame_equal(before.fit, after.fit)
    pd.testing.assert_frame_equal(before.validation, after.validation)


def test_a_published_ct_slice_joins_training_and_holds_the_newest_blocks(project, fitted_parser):
    ct = publish_ct(project, fitted_parser)
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    assert len(data.fit) + len(data.validation) == 300 + 60
    assert set(data.validation["block_id"]) <= set(ct["block_id"])  # validation: the newest
    assert len(data.heldout) == 120  # held-out stays the benchmark


def test_a_partly_published_ct_slice_is_refused(project, fitted_parser):
    ct = publish_ct(project, fitted_parser)
    ct.iloc[:-1].to_parquet(project / "data/features/ct.parquet", index=False)
    with pytest.raises(ValueError, match="differ"):
        train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)


def test_training_without_mlflow(project, monkeypatch, capsys):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    train.main(cli_args(project))
    assert "skipped MLflow" in capsys.readouterr().err
    metrics = json.loads((project / "artifacts/train_metrics.json").read_text())
    assert set(metrics["heldout"]) >= {"precision", "recall", "f1", "fpr", "roc_auc"}
    assert (project / "artifacts/model/MLmodel").is_file()
    timing = json.loads((project / "artifacts/train_timing.json").read_text())
    assert "fit_seconds" in timing and "fit_seconds" not in json.dumps(metrics)


def test_logged_run_has_lineage_tags(project, tmp_path, monkeypatch):
    uri = f"sqlite:///{(tmp_path / 'mlflow.db').as_posix()}"
    monkeypatch.setenv("MLFLOW_TRACKING_URI", uri)
    mlflow.set_tracking_uri(uri)
    mlflow.create_experiment(train.EXPERIMENT, artifact_location=(tmp_path / "mlart").as_uri())
    monkeypatch.chdir(project)  # outside the repo: git tags fall back to "unknown"
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    result = train.train_and_evaluate(data, TRAIN_PARAMS)
    parser = Parser.load(project / "artifacts/parser")
    tags = train.lineage(project / "dvc.lock", parser)
    params = {"masks": [], "sim_th": 0.5, "depth": 4, "max_children": 100}
    run_id = train.log_run(
        result, data, project / "artifacts/parser", params, tags, "t", False, project / "dvc.lock"
    )

    run = MlflowClient(uri).get_run(run_id)
    # the dvc.lock the run trained from is on the run (problem 43)
    logged = MlflowClient(uri).download_artifacts(run_id, "lineage/dvc.lock", str(tmp_path))
    assert Path(logged).read_bytes() == (project / "dvc.lock").read_bytes()
    for tag in (
        "git_sha",
        "git_dirty",
        "dvc_md5_features_train",
        "dvc_md5_features_heldout",
        "dvc_md5_parser",
        "parser_version",
        "feature_columns",
        "feature_columns_sha256",
        "threshold",
        "threshold_quantile",
        "threshold_next_score",
    ):
        assert run.data.tags.get(tag), tag
    assert float(run.data.tags["threshold_quantile"]) < float(run.data.tags["threshold"])
    assert "val_tied_at_quantile" in run.data.metrics
    assert run.data.tags["dvc_md5_features_train"] == "a" * 32
    assert run.data.tags["dvc_md5_data_ct"] == "c" * 32 + ".dir"  # the CT data version
    assert run.data.tags["parser_version"] == parser.version
    assert "heldout_f1" in run.data.metrics and "val_f1" in run.data.metrics
    assert run.data.params["train.n_estimators"] == "50"
    mlflow.set_tracking_uri(None)


def test_param_overrides_leave_params_yaml_alone(project, monkeypatch):
    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    before = (project / "params.yaml").read_text()
    train.main([*cli_args(project), "--set", "n_estimators=5", "--set", "max_samples=16"])
    metrics = json.loads((project / "artifacts/train_metrics.json").read_text())
    assert (metrics["params"]["n_estimators"], metrics["params"]["max_samples"]) == (5, 16)
    assert (project / "params.yaml").read_text() == before
    with pytest.raises(SystemExit, match="KEY=VALUE"):
        train.main([*cli_args(project), "--set", "no_such_param=1"])


def test_the_saved_model_is_portable_and_ships_only_the_scoring_code(project, monkeypatch):
    import mlflow.pyfunc
    import yaml

    from log_anomaly.packaging import MODEL_CODE_FILES

    monkeypatch.delenv("MLFLOW_TRACKING_URI", raising=False)
    train.main(cli_args(project))
    model_dir = project / "artifacts/model"
    conf = yaml.safe_load((model_dir / "MLmodel").read_text(encoding="utf-8"))
    # the file's name, not the absolute (machine-specific) path it was saved from
    assert conf["flavors"]["python_function"]["model_code_path"] == "pyfunc_model.py"
    assert sorted(p.name for p in (model_dir / "code/log_anomaly").iterdir()) == sorted(
        MODEL_CODE_FILES
    )
    mlflow.pyfunc.load_model(str(model_dir))  # and it loads from there
