"""Register a trained run in the MLflow Model Registry, only if it passes the gates.

    python -m log_anomaly.registry.register --run-id <id>
    python -m log_anomaly.registry.register --latest-train

- **All gates pass:** the run's logged model (`runs:/<id>/model`) becomes a new version of
  `log-anomaly-detector`, with the lineage and gate results as version tags, a
  short description, and the alias `challenger`. `champion` moves later: on kind and
  EKS, the reconciler (log_anomaly.registry.reconcile) sets it once a canary of that
  version is fully promoted; on the local Compose stack, a person runs
  scripts/promote.py.
- **Any gate fails:** no version is created; the reasons are printed and the
  exit code is 1 (an Airflow task fails on it).
- **Idempotent:** if a version already exists for the run, nothing happens
  (exit code 0).

Either way the gate report is logged with the run (`gates/gate_report.json`)
and the run gets `gate_*` tags. Registry stages are deprecated: only aliases
are used. Exit code 2 means the run can't be evaluated (not found, not
finished, no logged model).

Champion comparison: if the candidate and the champion were evaluated on the
same held-out features and parser version, their logged F1 values are
compared. Otherwise the champion (and, if its benchmark isn't the current one,
the candidate) is re-scored on the current held-out raw lines with its own
pyfunc, each model with its own parser; the report records which path was used.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from collections.abc import Callable
from functools import partial
from pathlib import Path

import yaml

from log_anomaly.registry.gates import (
    MISSING,
    REQUIRED_TAGS,
    ChampionScore,
    GateResult,
    GateSettings,
    champion_gate,
    lineage_gate,
    quality_gate,
    report,
    reproducibility_gate,
    same_benchmark,
)

MODEL_NAME = "log-anomaly-detector"
CHALLENGER, CHAMPION = "challenger", "champion"
EXPERIMENT = "log-anomaly"
MODEL_DESCRIPTION = (
    "Isolation Forest on Drain3 template counts per HDFS block. The model ships its own "
    "parser and feature code. Versions are registered only after passing the gates "
    "(log_anomaly.registry.gates); `challenger` = newest passing version. `champion` = the "
    "version serving all traffic: on kind and EKS, set by the reconciler after a fully "
    "promoted canary (its version tag previous_champion names the one before); on the local "
    "Compose stack, set by a person with scripts/promote.py."
)
REPORT_PATH = "gates/gate_report.json"
VERSION_METRICS = ("heldout_f1", "heldout_precision", "heldout_recall", "heldout_fpr")

# (model URI, threshold) -> held-out F1 on the current benchmark
Rescorer = Callable[[str, float], float]


class RegistrationError(Exception):
    """The run can't be evaluated at all (as opposed to failing a gate)."""


def heldout_md5(lock_path: Path) -> str:
    lock = yaml.safe_load(lock_path.read_text(encoding="utf-8"))["stages"]
    return next(
        o["md5"] for o in lock["features"]["outs"] if o["path"] == "data/features/heldout.parquet"
    )


def rescore_f1(model_uri: str, threshold: float, lines_path: Path, blocks_csv: Path) -> float:
    """Held-out F1 of a model, scored by its own pyfunc (its own parser) on raw lines."""
    import mlflow.pyfunc
    import pandas as pd

    from log_anomaly.features.counts import attach_labels
    from log_anomaly.training.evaluate import evaluate

    model = mlflow.pyfunc.load_model(model_uri)
    with lines_path.open("rb") as f:
        lines = [line.decode("utf-8", errors="replace") for line in f]
    out = model.predict(pd.DataFrame({"line": lines}))
    labels = attach_labels(out[["block_id"]], blocks_csv)["label"]
    if labels.isna().any():
        raise RegistrationError(f"{int(labels.isna().sum())} re-scored blocks have no label")
    return float(evaluate(labels.astype(int), out["score"].to_numpy(), threshold)["f1"])


def latest_train_run(client) -> str:
    exp = client.get_experiment_by_name(EXPERIMENT)
    runs = (
        client.search_runs(
            [exp.experiment_id],
            filter_string="tags.run_kind = 'train' and attributes.status = 'FINISHED'",
            order_by=["attributes.start_time DESC"],
            max_results=1,
        )
        if exp
        else []
    )
    if not runs:
        raise RegistrationError(f"no finished training run in experiment {EXPERIMENT!r}")
    return runs[0].info.run_id


def version_for_run(client, run_id: str):
    found = client.search_model_versions(f"name = '{MODEL_NAME}' and run_id = '{run_id}'")
    return min(found, key=lambda v: int(v.version)) if found else None


def logged_model_id(client, run) -> str | None:
    """The ID of the model the run logged as "model" (MLflow 3 LoggedModel)."""
    for output in (run.outputs.model_outputs if run.outputs else None) or []:
        if client.get_logged_model(output.model_id).name == "model":
            return output.model_id
    return None


def alias_version(client, alias: str):
    """The model version an alias points to, or None."""
    from mlflow.exceptions import MlflowException

    try:
        return client.get_model_version_by_alias(MODEL_NAME, alias)
    except MlflowException:
        return None  # no registered model yet, or the alias isn't set


def champion_score(client, candidate, champion, rescore: Rescorer, current_md5: str):
    """Both F1 values on one benchmark, or a failing GateResult if that's impossible."""
    cand_tags, cand_f1 = candidate.data.tags, candidate.data.metrics.get("heldout_f1")
    champ_run = client.get_run(champion.run_id)
    champ_tags, champ_f1 = champ_run.data.tags, champ_run.data.metrics.get("heldout_f1")
    if cand_f1 is None:
        return GateResult("champion", False, "the run has no heldout_f1 metric to compare")
    if same_benchmark(cand_tags, champ_tags) and champ_f1 is not None:
        note = (
            f"same benchmark: held-out features {cand_tags['dvc_md5_features_heldout'][:8]}, "
            f"parser {cand_tags['parser_version']}"
        )
        return ChampionScore(str(champion.version), champ_f1, cand_f1, "logged metrics", note)

    champ_uri = f"models:/{MODEL_NAME}/{champion.version}"
    champ_f1 = rescore(champ_uri, float(champ_tags["threshold"]))
    if cand_tags.get("dvc_md5_features_heldout") == current_md5:
        note = "different benchmark or parser: champion re-scored on the current held-out lines"
    else:
        cand_f1 = rescore(f"runs:/{candidate.info.run_id}/model", float(cand_tags["threshold"]))
        note = "neither run is on the current benchmark: both re-scored on the current lines"
    return ChampionScore(str(champion.version), champ_f1, cand_f1, "re-scored", note)


def evaluate_run(client, run, settings: GateSettings, rescore: Rescorer, current_md5: str):
    tags, metrics = run.data.tags, run.data.metrics
    champion = alias_version(client, CHAMPION)
    if champion is None:
        champ = champion_gate(None, settings)
    else:
        score = champion_score(client, run, champion, rescore, current_md5)
        champ = score if isinstance(score, GateResult) else champion_gate(score, settings)
    return [
        quality_gate(metrics, settings),
        champ,
        reproducibility_gate(tags),
        lineage_gate(tags),
    ]


def _check_run(client, run_id: str):
    from mlflow.exceptions import MlflowException

    try:
        run = client.get_run(run_id)
    except MlflowException as e:
        raise RegistrationError(f"run {run_id} not found") from e
    if run.info.status != "FINISHED":
        raise RegistrationError(f"run {run_id} is {run.info.status}, not FINISHED")
    if logged_model_id(client, run) is None:
        raise RegistrationError(f"run {run_id} has no logged model (sweep runs don't log one)")
    return run


def _version_tags(run, results: list[GateResult]) -> dict:
    tags = run.data.tags
    out = {
        k: tags[k]
        for k in (*REQUIRED_TAGS, "git_dirty", "git_changes")
        if tags.get(k) not in MISSING
    }
    out["run_id"] = run.info.run_id
    out.update({f"gate_{r.gate}": r.status for r in results})
    out["gate_result"] = "pass"
    out["gate_champion_path"] = next(r for r in results if r.gate == "champion").details["path"]
    for m in VERSION_METRICS:
        if m in run.data.metrics:
            out[m] = repr(run.data.metrics[m])
    return out


def _description(run, results: list[GateResult]) -> str:
    t, m = run.data.tags, run.data.metrics
    champ = next(r for r in results if r.gate == "champion")
    return (
        f"Held-out F1 {m['heldout_f1']:.4f} (precision {m.get('heldout_precision', 0):.4f}, "
        f"recall {m.get('heldout_recall', 0):.4f}, FPR {m['heldout_fpr']:.4%}), "
        f"threshold {float(t['threshold']):.4f}. "
        f"Data: features train {t['dvc_md5_features_train'][:8]}, held-out "
        f"{t['dvc_md5_features_heldout'][:8]}. Parser {t['parser_version']} "
        f"(md5 {t['dvc_md5_parser'][:8]}). Commit {t['git_sha'][:7]}, run {run.info.run_id}. "
        f"Gates passed; champion gate: {champ.reason}."
    )


def register(
    client,
    run_id: str,
    settings: GateSettings,
    rescore: Rescorer,
    current_md5: str,
    out=print,
    record: dict | None = None,
) -> int:
    """Gate, then register. Returns the exit code (0 registered or already, 1 gates failed).

    If `record` is given, it receives the outcome for machines: "outcome"
    ("registered", "already registered" or "rejected"), "version", and the
    failing gates' reasons.
    """
    import mlflow

    record = {} if record is None else record
    record.update(run_id=run_id, version=None, reasons=[])
    existing = version_for_run(client, run_id)
    if existing is not None:
        out(f"run {run_id} is already registered as {MODEL_NAME} v{existing.version}: no change")
        record.update(outcome="already registered", version=str(existing.version))
        return 0
    run = _check_run(client, run_id)
    results = evaluate_run(client, run, settings, rescore, current_md5)
    rep = report(run_id, results, settings)
    client.log_text(run_id, json.dumps(rep, indent=2) + "\n", REPORT_PATH)
    client.set_tag(run_id, "gate_result", rep["result"])
    for r in results:
        client.set_tag(run_id, f"gate_{r.gate}", r.status)

    out(f"run {run_id}")
    for r in results:
        out(f"  [{r.status}] {r.gate}: {r.reason}")
    if rep["result"] != "pass":
        failed = [r.gate for r in results if not r.passed]
        out(f"NOT registered: failed {', '.join(failed)} (gate report: {REPORT_PATH})")
        record.update(
            outcome="rejected", reasons=[f"{r.gate}: {r.reason}" for r in results if not r.passed]
        )
        return 1

    found = client.search_registered_models(f"name = '{MODEL_NAME}'")
    if not found:
        client.create_registered_model(MODEL_NAME, description=MODEL_DESCRIPTION)
    elif found[0].description != MODEL_DESCRIPTION:  # a model registered by older code
        client.update_registered_model(MODEL_NAME, description=MODEL_DESCRIPTION)
    mv = mlflow.register_model(
        f"models:/{logged_model_id(client, run)}", MODEL_NAME, tags=_version_tags(run, results)
    )
    client.update_model_version(MODEL_NAME, mv.version, description=_description(run, results))
    client.set_registered_model_alias(MODEL_NAME, CHALLENGER, mv.version)
    champion = alias_version(client, CHAMPION)
    out(
        f"registered {MODEL_NAME} v{mv.version}, alias {CHALLENGER}"
        f" (champion: {f'v{champion.version}' if champion else 'none'})"
    )
    record.update(outcome="registered", version=str(mv.version))
    return 0


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Register a run if it passes the gates.")
    which = ap.add_mutually_exclusive_group(required=True)
    which.add_argument("--run-id")
    which.add_argument("--latest-train", action="store_true", help="the newest training run")
    ap.add_argument("--params", type=Path, default=Path("params.yaml"))
    ap.add_argument("--lock", type=Path, default=Path("dvc.lock"))
    ap.add_argument("--heldout-lines", type=Path, default=Path("data/splits/heldout.log"))
    ap.add_argument("--blocks", type=Path, default=Path("data/splits/blocks.csv"))
    ap.add_argument(
        "--outcome-file", type=Path, help="write the outcome as JSON here (for the Airflow DAG)"
    )
    ap.add_argument(
        "--pull-missing",
        action="store_true",
        help="if a re-score needs the held-out lines or blocks.csv and they're missing, pull them",
    )
    args = ap.parse_args(argv)

    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(errors="replace")
    os.environ.setdefault("MLFLOW_ENABLE_ARTIFACTS_PROGRESS_BAR", "false")
    os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
    if not os.environ.get("MLFLOW_TRACKING_URI"):
        sys.exit("set MLFLOW_TRACKING_URI")

    from mlflow import MlflowClient

    client = MlflowClient()
    settings = GateSettings.from_params(yaml.safe_load(args.params.read_text(encoding="utf-8")))
    rescore = partial(rescore_f1, lines_path=args.heldout_lines, blocks_csv=args.blocks)
    if args.pull_missing:
        rescore = _pulling(rescore, [args.heldout_lines, args.blocks])
    record: dict = {}
    try:
        run_id = args.run_id or latest_train_run(client)
        code = register(client, run_id, settings, rescore, heldout_md5(args.lock), record=record)
    except RegistrationError as e:
        print(f"error: {e}", file=sys.stderr)
        code = 2
        record.update(outcome="error", error=str(e))
    if args.outcome_file:
        args.outcome_file.write_text(json.dumps(record) + "\n", encoding="utf-8", newline="\n")
    sys.exit(code)


def _pulling(rescore: Rescorer, paths: list[Path]) -> Rescorer:
    """Wrap a rescorer so missing DVC-tracked inputs are pulled first (only if a re-score runs)."""

    def wrapped(model_uri: str, threshold: float) -> float:
        missing = [str(p) for p in paths if not p.exists()]
        if missing:
            subprocess.run(["dvc", "pull", *missing], check=True)
        return rescore(model_uri, threshold)

    return wrapped


if __name__ == "__main__":
    main()
