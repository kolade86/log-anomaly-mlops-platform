"""A small hyperparameter sweep, tracked in MLflow.

    MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/sweep.py [--out runs.csv]

Trains one run per combination of the grid below on the same data, threshold
rule and evaluation as the DVC `train` stage, and logs each as an MLflow run
(params, metrics, lineage tags and the small artifacts; the model itself is not
logged, to keep the store small). DVC outputs are not changed.

Prints the runs ranked by held-out F1 and exports them with mlflow.search_runs.
Held-out is the fixed benchmark, so this ranking is for reporting: picking
hyperparameters by it would tune on the benchmark. Validation F1 is shown too.
"""

from __future__ import annotations

import argparse
import itertools
import os
import sys
import time
from pathlib import Path

import mlflow
import yaml

from log_anomaly.parsing.templates import Parser
from log_anomaly.training import train

GRID = {
    "n_estimators": [100, 300],
    "max_samples": [256, 1024],
    "alert_rate": [0.02, 0.03, 0.05],
}
COLUMNS = {
    "tags.mlflow.runName": "run",
    "params.train.n_estimators": "n_estimators",
    "params.train.max_samples": "max_samples",
    "params.train.alert_rate": "alert_rate",
    "metrics.val_f1": "val_f1",
    "metrics.heldout_f1": "heldout_f1",
    "metrics.heldout_precision": "heldout_precision",
    "metrics.heldout_recall": "heldout_recall",
    "metrics.heldout_fpr": "heldout_fpr",
    "metrics.heldout_alert_rate": "heldout_alert_rate",
    "metrics.heldout_roc_auc": "heldout_roc_auc",
    "metrics.heldout_average_precision": "heldout_average_precision",
    "run_id": "run_id",
}


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--out", type=Path, help="CSV file for the exported runs")
    args = ap.parse_args(argv)
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        sys.exit("set MLFLOW_TRACKING_URI (the sweep only makes sense with MLflow)")
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(errors="replace")
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")

    all_params = yaml.safe_load(Path("params.yaml").read_text(encoding="utf-8"))
    base = all_params["train"]
    parser_dir = Path("artifacts/parser")
    parser = Parser.load(parser_dir)
    data = train.load_data(
        Path("data/features"), Path("data/splits/blocks.csv"), base["validation_fraction"]
    )
    sweep_id = time.strftime("%Y%m%d-%H%M%S")
    tags = {**train.lineage(Path("dvc.lock"), parser), "sweep": sweep_id, "run_kind": "sweep"}

    combos = [dict(zip(GRID, values, strict=True)) for values in itertools.product(*GRID.values())]
    for i, combo in enumerate(combos, start=1):
        result = train.train_and_evaluate(data, {**base, **combo})
        result.metrics["parser_version"] = parser.version
        train.log_run(
            result,
            data,
            parser_dir,
            all_params["parser"],
            tags,
            run_name=f"sweep-{i:02d}",
            log_model=False,
        )
        h = result.metrics["heldout"]
        print(f"{i:2d}/{len(combos)} {combo}  heldout F1 {h['f1']:.4f}", file=sys.stderr)

    runs = mlflow.search_runs(
        experiment_names=[train.EXPERIMENT],
        filter_string=f"tags.sweep = '{sweep_id}'",
        order_by=["metrics.heldout_f1 DESC"],
    )
    table = runs[list(COLUMNS)].rename(columns=COLUMNS)
    print(f"\nSweep {sweep_id}: {len(table)} runs, ranked by held-out F1\n")
    print(table.drop(columns="run_id").round(4).to_string(index=False))
    if args.out:
        args.out.parent.mkdir(parents=True, exist_ok=True)
        table.to_csv(args.out, index=False, lineterminator="\n")
        print(f"\nexported to {args.out}")


if __name__ == "__main__":
    main()
