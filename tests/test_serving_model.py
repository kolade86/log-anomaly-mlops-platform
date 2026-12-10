import mlflow.pyfunc
import numpy as np
import pandas as pd
import pytest

from conftest import FIXTURE_LINES, TRAIN_PARAMS
from log_anomaly.features.counts import featurize, to_x
from log_anomaly.parsing.templates import Parser
from log_anomaly.training import train


@pytest.fixture
def saved_model(project, tmp_path):
    data = train.load_data(project / "data/features", project / "data/splits/blocks.csv", 0.1)
    result = train.train_and_evaluate(data, TRAIN_PARAMS)
    out = tmp_path / "model"
    train.save_model(result, data, project / "artifacts/parser", out)
    return out, result, Parser.load(project / "artifacts/parser")


def raw_lines() -> pd.DataFrame:
    return pd.DataFrame({"line": [x.decode() for x in FIXTURE_LINES]})


def test_pyfunc_matches_the_direct_pipeline(saved_model):
    path, result, parser = saved_model
    model = mlflow.pyfunc.load_model(str(path))
    out = model.predict(raw_lines())

    feats = featurize(raw_lines()["line"], parser)  # parse -> features -> model
    direct = -result.estimator.score_samples(to_x(feats))
    assert list(out["block_id"]) == list(feats["block_id"])
    np.testing.assert_array_equal(out["score"].to_numpy(), direct)
    np.testing.assert_array_equal(out["is_anomaly"].to_numpy(), direct > result.threshold)
    assert list(out.columns) == ["block_id", "score", "is_anomaly", "unknown_lines", "n_lines"]


def test_pyfunc_on_raw_lines_with_an_unknown_line(saved_model):
    path, _, _ = saved_model
    model = mlflow.pyfunc.load_model(str(path))
    lines = pd.DataFrame(
        {
            "line": [
                "081109 203518 143 INFO dfs.DataNode$DataXceiver: Receiving block blk_42 "
                "src: /10.250.19.102:54106 dest: /10.250.19.102:50010\r\n",
                "081109 203519 9 WARN dfs.Strange: Something never seen before blk_42",
                "081109 203520 9 INFO dfs.X: a line about no block in particular",
            ],
            "block_id": ["", None, "blk_42"],  # the last line belongs to blk_42 by assignment
        }
    )
    out = model.predict(lines)
    assert out["block_id"].tolist() == ["blk_42"]
    row = out.iloc[0]
    assert (row["n_lines"], row["unknown_lines"]) == (3, 2)
    assert np.isfinite(row["score"])
