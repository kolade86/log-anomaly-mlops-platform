"""Train the Isolation Forest on template-count features, evaluate, and track.

    python -m log_anomaly.training.train     the DVC `train` stage

One-off runs (for example a deliberately weak model) can override train
params without touching params.yaml, and write their local outputs elsewhere:

    python -m log_anomaly.training.train --set n_estimators=5 --run-name weak
        --model-out <dir>/model --metrics-out <dir>/m.json --timing-out <dir>/t.json

Overrides are recorded on the MLflow run (tag `train_overrides`).

Evaluation design:

- **Fit** on the first 90% of train blocks by first-seen time, without labels
  (Isolation Forest is unsupervised).
- **Validation:** the last 10% of train blocks by first-seen time. Its scores
  set the threshold: the quantile that flags `alert_rate` of blocks, moved up to
  the midpoint before the next distinct score, so no block sits exactly on it
  (training/evaluate.py). No labels are involved; validation labels are only
  reported. The quantile, the next score and the number of validation blocks
  tied at the quantile are logged with the threshold.
- **Held-out** (`data/features/heldout.parquet`) is the fixed benchmark: every
  model version is scored on the same blocks, so in stage 4 a challenger and
  the champion are always compared on identical data. It never influences
  fitting or the threshold.
- **CT slice:** once published (data/ct.dvc, so `data/features/ct.parquet` has
  rows), its blocks join the train blocks: fit and validation are then cut from
  train + CT by first-seen time, so validation is the newest blocks. Unpublished
  (no rows), the model is exactly the train-only one. Held-out stays the
  benchmark either way.

Labels are used only to evaluate. Local outputs (the MLflow-format model in
artifacts/model, deterministic metrics, separate timings) are always written;
the run is also logged to MLflow when MLFLOW_TRACKING_URI is set.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import shutil
import subprocess
import sys
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np
import pandas as pd
import yaml
from sklearn.ensemble import IsolationForest

from log_anomaly.features.counts import to_x
from log_anomaly.packaging import log_model as log_pyfunc_model
from log_anomaly.packaging import pyfunc_kwargs
from log_anomaly.packaging import save_model as save_pyfunc_model
from log_anomaly.parsing.templates import Parser
from log_anomaly.serving_model import anomaly_scores
from log_anomaly.training.evaluate import choose_threshold, evaluate

EXPERIMENT = "log-anomaly"
MODEL_PARAMS = ("n_estimators", "max_samples", "max_features", "random_state")


def _dump(obj: dict, path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")


def split_by_time(blocks: pd.DataFrame, validation_fraction: float) -> tuple[set, set]:
    """(fit IDs, validation IDs): validation is the latest share of blocks by first-seen."""
    if not 0 < validation_fraction < 1:
        raise ValueError(f"validation_fraction must be between 0 and 1: {validation_fraction}")
    ordered = blocks.sort_values(["first_seen", "block_id"], kind="stable")["block_id"].tolist()
    n_val = max(1, math.ceil(len(ordered) * validation_fraction))
    return set(ordered[:-n_val]), set(ordered[-n_val:])


@dataclass
class Dataset:
    fit: pd.DataFrame
    validation: pd.DataFrame
    heldout: pd.DataFrame


def load_data(features_dir: Path, blocks_csv: Path, validation_fraction: float) -> Dataset:
    train = pd.read_parquet(features_dir / "train.parquet")
    heldout = pd.read_parquet(features_dir / "heldout.parquet")
    ct_path = features_dir / "ct.parquet"
    ct = pd.read_parquet(ct_path) if ct_path.exists() else train.iloc[:0]
    splits = {"train", "ct"} if len(ct) else {"train"}  # the CT slice once published
    blocks = pd.read_csv(blocks_csv, usecols=["block_id", "first_seen", "split"], dtype="str")
    blocks = blocks[blocks["split"].isin(splits)]
    if len(ct):
        train = pd.concat([train, ct], ignore_index=True)
    if set(blocks["block_id"]) != set(train["block_id"]):
        raise ValueError(f"the features and the {sorted(splits)} blocks in blocks.csv differ")
    fit_ids, val_ids = split_by_time(blocks, validation_fraction)
    in_val = train["block_id"].isin(val_ids)
    return Dataset(
        train[~in_val].reset_index(drop=True), train[in_val].reset_index(drop=True), heldout
    )


@dataclass
class TrainResult:
    estimator: IsolationForest
    threshold: float
    metrics: dict
    val_scores: np.ndarray
    fit_seconds: float


def train_and_evaluate(data: Dataset, params: dict) -> TrainResult:
    estimator = IsolationForest(**{k: params[k] for k in MODEL_PARAMS})
    start = time.perf_counter()
    estimator.fit(to_x(data.fit))  # no labels: to_x drops them
    fit_seconds = time.perf_counter() - start

    val_scores = anomaly_scores(estimator, data.validation)
    choice = choose_threshold(val_scores, params["alert_rate"])
    threshold = choice["threshold"]
    print(
        f"threshold {threshold!r}: from the quantile {choice['quantile']!r} "
        f"({choice['tied_at_quantile']} validation blocks tied at it) to the midpoint before "
        f"the next distinct validation score {choice['next_score']!r}"
    )
    heldout_scores = anomaly_scores(estimator, data.heldout)
    columns = list(to_x(data.fit).columns)
    metrics = {
        "params": {k: params[k] for k in ("validation_fraction", *MODEL_PARAMS, "alert_rate")},
        "threshold": threshold,
        "threshold_choice": choice,
        "feature_columns_sha256": hashlib.sha256(",".join(columns).encode()).hexdigest(),
        "n_features": len(columns),
        "rows": {
            "fit": len(data.fit),
            "validation": len(data.validation),
            "heldout": len(data.heldout),
        },
        "validation": evaluate(data.validation["label"], val_scores, threshold),
        "heldout": evaluate(data.heldout["label"], heldout_scores, threshold),
    }
    return TrainResult(estimator, threshold, metrics, val_scores, fit_seconds)


def score_plot(result: TrainResult, data: Dataset, path: Path) -> None:
    """Validation score distribution, normal vs anomalous, with the threshold."""
    import matplotlib

    matplotlib.use("Agg")
    import matplotlib.pyplot as plt

    labels = data.validation["label"].to_numpy()
    fig, ax = plt.subplots(figsize=(7, 4))
    bins = np.linspace(result.val_scores.min(), result.val_scores.max(), 60)
    for value, name in ((0, "normal"), (1, "anomalous")):
        ax.hist(result.val_scores[labels == value], bins=bins, alpha=0.6, label=name, density=True)
    ax.axvline(result.threshold, color="black", linestyle="--", label="threshold")
    ax.set(xlabel="anomaly score (higher = more anomalous)", ylabel="density (log)", yscale="log")
    ax.set_title("Validation blocks")
    ax.legend()
    fig.tight_layout()
    fig.savefig(path, dpi=110)
    plt.close(fig)


def _git(*args: str, strip: bool = True) -> str | None:
    """Git's stdout, or None if git fails. Pass strip=False for `status
    --porcelain`: its lines start with a two-letter status that may be a space."""
    try:
        out = subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout
    except (OSError, subprocess.CalledProcessError):
        return None
    return out.strip() if strip else out


MAX_CHANGES = 20  # listed in the `git_changes` tag; more means "truncated"


def changed_paths(porcelain: str) -> list[str]:
    """Paths from `git status --porcelain` (v1), relative to the repo root.

    Each line is "XY path": two status letters (either may be a space), a space,
    then the path. Slice the raw line; stripping it first would turn
    " M dvc.lock" into "vc.lock".
    """
    paths = []
    for line in porcelain.splitlines():
        if len(line) > 3:
            path = line[3:].split(" -> ")[-1]  # a rename lists "old -> new"
            paths.append(path.strip('"'))
    if len(paths) > MAX_CHANGES:
        paths = [*paths[: MAX_CHANGES - 1], f"... and {len(paths) - MAX_CHANGES + 1} more"]
    return paths


# set by the Airflow pipeline (log_anomaly.orchestration.pipeline.RUN_TAGS_ENV)
RUN_TAGS_ENV = "LOG_ANOMALY_RUN_TAGS"
PIPELINE_TAGS = ("pipeline_key", "airflow_dag_run_id", "git_ref")


def pipeline_tags(environ=None) -> dict:
    """The pipeline's tags for this run (from RUN_TAGS_ENV, JSON), so idempotency
    and lineage don't depend on a step after training."""
    raw = (os.environ if environ is None else environ).get(RUN_TAGS_ENV)
    if not raw:
        return {}
    given = json.loads(raw)
    return {name: str(given[name]) for name in PIPELINE_TAGS if given.get(name)}


def lineage(lock_path: Path, parser: Parser) -> dict:
    """Tags tying a run to its code, data and parser."""
    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))["stages"]

    def out_md5(stage: str, path: str) -> str:
        return next(o["md5"] for o in lock[stage]["outs"] if o["path"] == path)

    def dep_md5(stage: str, path: str) -> str:
        return next((d["md5"] for d in lock[stage].get("deps", []) if d["path"] == path), "none")

    status = _git("status", "--porcelain", strip=False)
    changes = None if status is None else changed_paths(status)
    return {
        "git_sha": _git("rev-parse", "HEAD") or "unknown",
        "git_dirty": "unknown" if changes is None else str(bool(changes)).lower(),
        # which paths: the reproducibility gate accepts a run whose only changes are
        # pipeline-generated (log_anomaly.registry.gates.pipeline_generated)
        "git_changes": "unknown" if changes is None else json.dumps(changes[:MAX_CHANGES]),
        "dvc_md5_features_train": out_md5("features", "data/features/train.parquet"),
        "dvc_md5_features_heldout": out_md5("features", "data/features/heldout.parquet"),
        "dvc_md5_parser": out_md5("parse", "artifacts/parser"),
        # the data versions (data/raw.dvc, data/ct.dvc) this run was trained on
        "dvc_md5_data_raw": dep_md5("split", "data/raw") if "split" in lock else "none",
        "dvc_md5_data_ct": dep_md5("features", "data/ct"),
        "parser_version": parser.version,
    }


def _mlflow_metrics(metrics: dict, fit_seconds: float) -> dict:
    out = {"training_seconds": round(fit_seconds, 3)}
    for prefix, key in (("val", "validation"), ("heldout", "heldout")):
        for name, value in metrics[key].items():
            if not (isinstance(value, float) and math.isnan(value)):
                out[f"{prefix}_{name}"] = value
    for name, n in metrics["rows"].items():
        out[f"rows_{name}"] = n
    out["val_tied_at_quantile"] = metrics["threshold_choice"]["tied_at_quantile"]
    return out


def log_run(
    result: TrainResult,
    data: Dataset,
    parser_dir: Path,
    parser_params: dict,
    tags: dict,
    run_name: str | None = None,
    log_model: bool = True,
    lock_path: Path | None = None,
) -> str:
    """Log one run to the current MLflow tracking URI; returns the run ID.

    `lock_path` is the dvc.lock the run trained from, logged as lineage/dvc.lock
    so the data lineage stays on the run even though dvc.lock may be uncommitted.
    """
    import mlflow

    metrics = result.metrics
    mlflow.set_experiment(EXPERIMENT)
    # tags go on at creation, so even a run whose logging later fails carries them
    with (
        mlflow.start_run(run_name=run_name, tags=tags) as run,
        tempfile.TemporaryDirectory() as tmp,
    ):
        tmp = Path(tmp)
        mlflow.log_params({f"train.{k}": v for k, v in metrics["params"].items()})
        mlflow.log_params(
            {
                "parser.masks": json.dumps(parser_params["masks"]),
                **{f"parser.{k}": parser_params[k] for k in ("sim_th", "depth", "max_children")},
            }
        )
        mlflow.log_metrics(_mlflow_metrics(metrics, result.fit_seconds))
        columns = list(to_x(data.fit).columns)
        mlflow.set_tags(
            {
                "threshold": repr(result.threshold),
                "threshold_quantile": repr(metrics["threshold_choice"]["quantile"]),
                "threshold_next_score": repr(metrics["threshold_choice"]["next_score"]),
                "feature_columns": ",".join(columns),
                "feature_columns_sha256": metrics["feature_columns_sha256"],
            }
        )
        _dump(metrics, tmp / "train_metrics.json")
        score_plot(result, data, tmp / "validation_scores.png")
        for f in ("train_metrics.json", "validation_scores.png"):
            mlflow.log_artifact(str(tmp / f))
        for f in ("templates.json", "parser.json"):
            mlflow.log_artifact(str(parser_dir / f), artifact_path="parser")
        if lock_path is not None:
            mlflow.log_artifact(str(lock_path), artifact_path="lineage")
        if log_model:
            kwargs = pyfunc_kwargs(
                tmp / "model_files", parser_dir, result.estimator, result.threshold, columns
            )
            log_pyfunc_model("model", **kwargs)  # a portable model-code path
        return run.info.run_id


def save_model(result: TrainResult, data: Dataset, parser_dir: Path, out: Path) -> None:
    """The MLflow-format model, saved locally (the DVC output)."""

    shutil.rmtree(out, ignore_errors=True)
    columns = list(to_x(data.fit).columns)
    with tempfile.TemporaryDirectory() as tmp:
        kwargs = pyfunc_kwargs(Path(tmp), parser_dir, result.estimator, result.threshold, columns)
        save_pyfunc_model(out, **kwargs)  # a portable model-code path


def _overrides(pairs: list[str], params: dict) -> dict:
    out = {}
    for pair in pairs:
        key, sep, value = pair.partition("=")
        if not sep or key not in params:
            raise SystemExit(f"--set expects KEY=VALUE with KEY one of {sorted(params)}: {pair!r}")
        out[key] = yaml.safe_load(value)
    return out


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Train, evaluate and track the anomaly model.")
    ap.add_argument("--params", type=Path, default=Path("params.yaml"))
    ap.add_argument("--features", type=Path, default=Path("data/features"))
    ap.add_argument("--blocks", type=Path, default=Path("data/splits/blocks.csv"))
    ap.add_argument("--parser", type=Path, default=Path("artifacts/parser"))
    ap.add_argument("--lock", type=Path, default=Path("dvc.lock"))
    ap.add_argument("--model-out", type=Path, default=Path("artifacts/model"))
    ap.add_argument("--metrics-out", type=Path, default=Path("artifacts/train_metrics.json"))
    ap.add_argument("--timing-out", type=Path, default=Path("artifacts/train_timing.json"))
    ap.add_argument(
        "--set",
        action="append",
        default=[],
        metavar="KEY=VALUE",
        help="override a train param for this run only (params.yaml is not changed)",
    )
    ap.add_argument("--run-name", default="train")
    args = ap.parse_args(argv)

    # MLflow prints an emoji with each run URL; a Windows console encoding
    # (cp1252) can't encode it, so replace what can't be encoded instead of failing.
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    os.environ.setdefault("MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR", "false")
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

    start = time.perf_counter()
    all_params = yaml.safe_load(args.params.read_text(encoding="utf-8"))
    params = all_params["train"]
    overrides = _overrides(args.set, params)
    params = {**params, **overrides}
    parser = Parser.load(args.parser)
    data = load_data(args.features, args.blocks, params["validation_fraction"])
    result = train_and_evaluate(data, params)
    result.metrics["parser_version"] = parser.version

    save_model(result, data, args.parser, args.model_out)
    _dump(result.metrics, args.metrics_out)
    print(json.dumps({k: result.metrics[k] for k in ("threshold", "validation", "heldout")}))

    run_id = None
    if os.environ.get("MLFLOW_TRACKING_URI"):
        tags = {**lineage(args.lock, parser), **pipeline_tags(), "run_kind": "train"}
        if overrides:
            tags["train_overrides"] = json.dumps(overrides, sort_keys=True)
        run_id = log_run(
            result,
            data,
            args.parser,
            all_params["parser"],
            tags,
            run_name=args.run_name,
            lock_path=args.lock,
        )
        print(f"MLflow run {run_id} in experiment {EXPERIMENT}", file=sys.stderr)
    else:
        print("MLFLOW_TRACKING_URI is not set: skipped MLflow logging", file=sys.stderr)
    _dump(
        {
            "fit_seconds": round(result.fit_seconds, 2),
            "total_seconds": round(time.perf_counter() - start, 2),
        },
        args.timing_out,
    )


if __name__ == "__main__":
    main()
