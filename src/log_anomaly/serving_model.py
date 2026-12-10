"""The model as it is served: raw log lines in, one anomaly score per block out.

An MLflow pyfunc model that packages its own preprocessing: the frozen parser
files, the Isolation Forest and the threshold, plus this package's code
(`code_paths`), so loading it needs no repository checkout. It reuses the
stage 2 functions (`Parser`, `featurize`, `to_x`); nothing is copied.

No pickle anywhere in the saved model:

- The wrapper is logged as **models from code**: `pyfunc_model.py` (in this
  package) is saved with the model and defines it with `set_model`, so MLflow
  doesn't cloudpickle a `PythonModel` object.
- The Isolation Forest is saved with **skops** and loaded with an explicit
  list of trusted types (`TRUSTED_TYPES`), never `trusted=True`. A file that
  needs any other type is refused.
- The parser is the stage 2 JSON; the threshold and columns are JSON.

Input: a DataFrame with `line` (raw log lines) and, optionally, `block_id`
(when missing or empty, it is taken from the line).
Output, one row per block: `block_id`, `score` (higher = more anomalous),
`is_anomaly` (score above the threshold), `unknown_lines`, `n_lines`.
"""

from __future__ import annotations

import json
import shutil
from importlib.metadata import version
from pathlib import Path

import mlflow.pyfunc
import numpy as np
import pandas as pd
import skops.io as sio
from mlflow.models import ModelSignature
from mlflow.types import ColSpec, Schema

import log_anomaly
from log_anomaly.features.counts import feature_columns, featurize, to_x
from log_anomaly.parsing.templates import Parser

ESTIMATOR_FILE = "estimator.skops"
CONFIG_FILE = "config.json"
MODEL_CODE = Path(__file__).with_name("pyfunc_model.py")
# Types skops must be told to trust for an IsolationForest, beyond its own
# safe defaults (found with skops.io.get_untrusted_types). Kept explicit and
# minimal: anything else in the file makes loading fail.
TRUSTED_TYPES = ["sklearn.tree._tree.Tree"]

OUTPUT_COLUMNS = ["block_id", "score", "is_anomaly", "unknown_lines", "n_lines"]

SIGNATURE = ModelSignature(
    inputs=Schema([ColSpec("string", "line"), ColSpec("string", "block_id", required=False)]),
    outputs=Schema(
        [
            ColSpec("string", "block_id"),
            ColSpec("double", "score"),
            ColSpec("boolean", "is_anomaly"),
            ColSpec("long", "unknown_lines"),
            ColSpec("long", "n_lines"),
        ]
    ),
)

INPUT_EXAMPLE = pd.DataFrame(
    {
        "line": [
            "081109 203518 143 INFO dfs.DataNode$DataXceiver: Receiving block "
            "blk_-1608999687919862906 src: /10.250.19.102:54106 dest: /10.250.19.102:50010",
            "081109 203519 145 INFO dfs.DataNode$PacketResponder: PacketResponder 2 for block "
            "blk_-1608999687919862906 terminating",
        ]
    }
)


def save_estimator(estimator, path: Path) -> None:
    sio.dump(estimator, path)


def load_estimator(path: Path):
    """Load a skops file, trusting only TRUSTED_TYPES (beyond skops' safe defaults)."""
    extra = sorted(set(sio.get_untrusted_types(file=path)) - set(TRUSTED_TYPES))
    if extra:
        raise ValueError(f"{path} contains types that aren't trusted: {extra}")
    return sio.load(path, trusted=TRUSTED_TYPES)


def anomaly_scores(estimator, features: pd.DataFrame) -> np.ndarray:
    """Higher = more anomalous: the negated Isolation Forest `score_samples`."""
    return -estimator.score_samples(to_x(features))


def score_lines(lines: pd.DataFrame, parser: Parser, estimator, threshold: float) -> pd.DataFrame:
    """Raw lines -> features (stage 2 code) -> one scored row per block."""
    block_ids = None
    if "block_id" in lines.columns:
        block_ids = [b if isinstance(b, str) and b else None for b in lines["block_id"]]
    features = featurize(lines["line"].astype(str), parser, block_ids=block_ids)
    scores = anomaly_scores(estimator, features) if len(features) else np.array([])
    return pd.DataFrame(
        {
            "block_id": features["block_id"].astype(str),
            "score": scores.astype("float64"),
            "is_anomaly": scores > threshold,
            "unknown_lines": features["unknown"].astype("int64"),
            "n_lines": features["n_lines"].astype("int64"),
        },
        columns=OUTPUT_COLUMNS,
    )


class LogAnomalyModel(mlflow.pyfunc.PythonModel):
    def load_context(self, context):
        self.parser = Parser.load(Path(context.artifacts["parser"]))
        self.estimator = load_estimator(Path(context.artifacts["estimator"]))
        config = json.loads(Path(context.artifacts["config"]).read_text(encoding="utf-8"))
        self.threshold = config["threshold"]
        if feature_columns(self.parser) != config["feature_columns"]:
            raise ValueError("the parser's templates don't match the model's feature columns")

    def predict(self, context, model_input: pd.DataFrame, params=None) -> pd.DataFrame:
        return score_lines(model_input, self.parser, self.estimator, self.threshold)


def pyfunc_kwargs(
    workdir: Path, parser_dir: Path, estimator, threshold: float, columns: list[str]
) -> dict:
    """Arguments for mlflow.pyfunc.save_model / log_model. Writes files into `workdir`.

    `python_model` is the path of the model-code file (models from code), not
    an object, so nothing is cloudpickled.
    """
    workdir.mkdir(parents=True, exist_ok=True)
    save_estimator(estimator, workdir / ESTIMATOR_FILE)
    (workdir / CONFIG_FILE).write_text(
        json.dumps({"threshold": threshold, "feature_columns": columns}, indent=2) + "\n",
        encoding="utf-8",
        newline="\n",
    )
    code = workdir / "code" / "log_anomaly"
    shutil.rmtree(code, ignore_errors=True)
    shutil.copytree(
        Path(log_anomaly.__file__).parent, code, ignore=shutil.ignore_patterns("__pycache__")
    )
    return {
        "python_model": str(code / MODEL_CODE.name),
        "artifacts": {
            "parser": str(parser_dir),
            "estimator": str(workdir / ESTIMATOR_FILE),
            "config": str(workdir / CONFIG_FILE),
        },
        "code_paths": [str(code)],
        "signature": SIGNATURE,
        "input_example": INPUT_EXAMPLE,
        "pip_requirements": [
            f"{name}=={version(name)}"
            for name in ("mlflow", "scikit-learn", "skops", "pandas", "pyyaml")
        ],
    }
