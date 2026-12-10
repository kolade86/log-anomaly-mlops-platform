from pathlib import Path

import mlflow.pyfunc
import numpy as np
import pandas as pd
import pytest
import skops.io as sio
import yaml

from conftest import FIXTURE_LINES, TRAIN_PARAMS
from log_anomaly.features.counts import featurize, to_x
from log_anomaly.parsing.templates import Parser
from log_anomaly.serving_model import ESTIMATOR_FILE, TRUSTED_TYPES, load_estimator
from log_anomaly.training import train

PICKLE_SUFFIXES = {".pkl", ".pickle", ".joblib", ".cloudpickle", ".dill"}


def assert_no_pickle(model_dir) -> None:
    """Fail on any pickle-like file in a saved model, by name or by content."""
    files = [f for f in Path(model_dir).rglob("*") if f.is_file()]
    assert files
    for f in files:
        assert f.suffix.lower() not in PICKLE_SUFFIXES, f
        head = f.read_bytes()[:2]
        # every pickle of protocol 2 or newer starts with PROTO (0x80) and the protocol number
        assert not (len(head) == 2 and head[0] == 0x80 and 2 <= head[1] <= 5), f
    flavor = yaml.safe_load((Path(model_dir) / "MLmodel").read_text())["flavors"]
    pyfunc = flavor["python_function"]
    assert "python_model" not in pyfunc  # no cloudpickled PythonModel
    assert pyfunc["loader_module"] == "mlflow.pyfunc.loaders.code_model"
    assert set(flavor) == {"python_function"}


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


def test_the_saved_model_has_no_pickle(saved_model):
    path, _, _ = saved_model
    assert_no_pickle(path)
    assert (path / "artifacts" / ESTIMATOR_FILE).is_file()
    assert (path / "pyfunc_model.py").is_file()  # models from code


def test_the_estimator_loads_with_only_the_trusted_types(saved_model):
    path, result, _ = saved_model
    file = path / "artifacts" / ESTIMATOR_FILE
    assert sio.get_untrusted_types(file=file) == TRUSTED_TYPES
    with pytest.raises(sio.exceptions.UntrustedTypesFoundException):
        sio.load(file)  # skops' defaults alone refuse it: the list is needed
    x = np.zeros((3, len(result.estimator.feature_names_in_)))
    frame = pd.DataFrame(x, columns=result.estimator.feature_names_in_)
    np.testing.assert_array_equal(
        load_estimator(file).score_samples(frame), result.estimator.score_samples(frame)
    )


class NotTrusted:
    pass


def test_a_file_with_any_other_type_is_refused(saved_model, tmp_path):
    _, result, _ = saved_model
    file = tmp_path / "bad.skops"
    sio.dump({"estimator": result.estimator, "extra": NotTrusted()}, file)
    with pytest.raises(ValueError, match="NotTrusted"):
        load_estimator(file)
