"""Shared fixtures: a parser fitted on the fixture log, and a small synthetic
project layout (features, blocks.csv, parser, params, dvc.lock) for training."""

from datetime import datetime, timedelta
from pathlib import Path

import numpy as np
import pandas as pd
import pytest
import yaml

from log_anomaly.features.counts import feature_columns
from log_anomaly.parsing.templates import fit, load_params, write_artifact

ROOT = Path(__file__).parent.parent
FIXTURES = Path(__file__).parent / "fixtures"
FIXTURE_LINES = (FIXTURES / "hdfs_sample.log").read_bytes().splitlines(keepends=True)
TRAIN_PARAMS = {
    "validation_fraction": 0.1,
    "n_estimators": 50,
    "max_samples": 64,
    "max_features": 1.0,
    "random_state": 7,
    "alert_rate": 0.1,
}


@pytest.fixture(scope="session")
def fitted_parser():
    return fit(FIXTURE_LINES, load_params(ROOT / "params.yaml"))


def synthetic_features(parser, n: int, seed: int, prefix: str) -> pd.DataFrame:
    """Normal blocks have about 3 of each of the first templates; anomalies fewer."""
    rng = np.random.default_rng(seed)
    cols = feature_columns(parser)
    labels = (rng.random(n) < 0.1).astype(int)
    data = np.zeros((n, len(cols)), dtype="int64")
    base = np.where(labels[:, None] == 1, rng.integers(0, 3, (n, 3)), 3)
    data[:, :3] = base
    data[:, -2] = (labels == 1) * rng.integers(0, 2, n)  # unknown lines
    data[:, -1] = data[:, :-1].sum(axis=1)
    df = pd.DataFrame(data, columns=cols)
    df.insert(0, "block_id", [f"blk_{prefix}{i}" for i in range(n)])
    df["label"] = pd.array(labels, dtype="Int8")
    return df


@pytest.fixture
def project(tmp_path, fitted_parser):
    """A tiny project layout the training CLI can run on."""
    write_artifact(fitted_parser, tmp_path / "artifacts" / "parser")
    feats = tmp_path / "data" / "features"
    feats.mkdir(parents=True)
    train = synthetic_features(fitted_parser.parser, 300, seed=1, prefix="1")
    heldout = synthetic_features(fitted_parser.parser, 120, seed=2, prefix="2")
    train.to_parquet(feats / "train.parquet", index=False)
    heldout.to_parquet(feats / "heldout.parquet", index=False)

    t0 = datetime(2008, 11, 9)
    blocks = pd.DataFrame(
        {
            "block_id": list(train["block_id"]) + list(heldout["block_id"]),
            "first_seen": [str(t0 + timedelta(minutes=i)) for i in range(420)],
            "label": "",
            "split": ["train"] * 300 + ["heldout"] * 120,
        }
    )
    (tmp_path / "data" / "splits").mkdir()
    blocks.to_csv(tmp_path / "data" / "splits" / "blocks.csv", index=False)

    params = yaml.safe_load((ROOT / "params.yaml").read_text(encoding="utf-8"))
    params["train"] = dict(TRAIN_PARAMS)
    (tmp_path / "params.yaml").write_text(yaml.safe_dump(params), encoding="utf-8")
    lock = {
        "stages": {
            "parse": {"outs": [{"path": "artifacts/parser", "md5": "p" * 32 + ".dir"}]},
            "features": {
                "deps": [{"path": "data/ct", "md5": "c" * 32 + ".dir"}],
                "outs": [
                    {"path": "data/features/train.parquet", "md5": "a" * 32},
                    {"path": "data/features/heldout.parquet", "md5": "b" * 32},
                ],
            },
        }
    }
    (tmp_path / "dvc.lock").write_text(yaml.safe_dump(lock), encoding="utf-8")
    return tmp_path


def cli_args(root: Path) -> list[str]:
    return [
        "--params", str(root / "params.yaml"),
        "--features", str(root / "data" / "features"),
        "--blocks", str(root / "data" / "splits" / "blocks.csv"),
        "--parser", str(root / "artifacts" / "parser"),
        "--lock", str(root / "dvc.lock"),
        "--model-out", str(root / "artifacts" / "model"),
        "--metrics-out", str(root / "artifacts" / "train_metrics.json"),
        "--timing-out", str(root / "artifacts" / "train_timing.json"),
    ]  # fmt: skip
