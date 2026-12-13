"""The registration gates: pure functions, no MLflow.

A trained run becomes a registered version only if all four pass:

1. **quality:** held-out F1 >= `min_heldout_f1` and held-out FPR <=
   `max_heldout_fpr` (a low FPR keeps alert fatigue down).
2. **champion:** if a champion exists, candidate F1 >= champion F1 +
   `min_champion_improvement` (default 0.0, so a tie passes). The two F1 values
   must come from the same benchmark; `same_benchmark` says whether the logged
   metrics can be compared, otherwise the caller re-scores (see
   `log_anomaly.registry.register`).
3. **reproducibility:** the run was trained from a committed tree
   (`git_dirty` is "false" and `git_sha` is known). The one exception is a
   run whose only changes are pipeline-generated (`pipeline_generated`):
   dvc.lock, which the stages rewrite in every Airflow task, and DVC's stage
   outputs. The data hashes are tags and dvc.lock is a run artifact.
4. **lineage:** every tag needed to trace the model back to its code, data and
   parser is present.

Each gate returns a `GateResult` with a plain-English reason that includes the
numbers and, on failure, the shortfall. Thresholds are inclusive: a value
exactly at a threshold passes (with a 1e-9 tolerance for float rounding).
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field

TOLERANCE = 1e-9
GATES = ("quality", "champion", "reproducibility", "lineage")
REQUIRED_TAGS = (
    "git_sha",
    "dvc_md5_features_train",
    "dvc_md5_features_heldout",
    "dvc_md5_parser",
    "parser_version",
    "feature_columns_sha256",
    "threshold",
)
MISSING = (None, "", "unknown")
# Uncommitted changes the reproducibility gate accepts: pipeline output, not code.
# PIPELINE_FILES are rewritten by `dvc repro`; DVC_OUTPUTS are the stage outs and
# metrics in dvc.yaml (gitignored by DVC, listed in case one ever shows up).
# tests/test_gates.py checks DVC_OUTPUTS against dvc.yaml.
PIPELINE_FILES = ("dvc.lock",)
DVC_OUTPUTS = (
    "data/splits/train.log",
    "data/splits/heldout.log",
    "data/splits/ct.log",
    "data/splits/blocks.csv",
    "data/splits/summary.json",
    "artifacts/parser",
    "artifacts/parse_metrics.json",
    "data/features/train.parquet",
    "data/features/heldout.parquet",
    "data/features/ct.parquet",
    "data/features/features_summary.json",
    "data/features/features_timing.json",
    "artifacts/model",
    "artifacts/train_metrics.json",
    "artifacts/train_timing.json",
)


def pipeline_generated(path: str) -> bool:
    """True for a path the DVC pipeline writes (so not a code change): dvc.lock,
    or a DVC stage output or anything inside one. Everything else is code."""
    path = path.strip().rstrip("/")
    return path in PIPELINE_FILES or any(
        path == out or path.startswith(out + "/") for out in DVC_OUTPUTS
    )


@dataclass(frozen=True)
class GateSettings:
    min_heldout_f1: float = 0.50
    max_heldout_fpr: float = 0.01
    min_champion_improvement: float = 0.0

    @classmethod
    def from_params(cls, params: Mapping) -> GateSettings:
        gate = params["gate"]
        return cls(
            float(gate["min_heldout_f1"]),
            float(gate["max_heldout_fpr"]),
            float(gate.get("min_champion_improvement", 0.0)),
        )


@dataclass(frozen=True)
class GateResult:
    gate: str
    passed: bool
    reason: str
    details: dict = field(default_factory=dict)

    @property
    def status(self) -> str:
        return "pass" if self.passed else "fail"


@dataclass(frozen=True)
class ChampionScore:
    """What the champion gate compares: both F1 values on one benchmark."""

    version: str
    champion_f1: float
    candidate_f1: float
    path: str  # "logged metrics" or "re-scored"
    note: str = ""


def quality_gate(metrics: Mapping[str, float], settings: GateSettings) -> GateResult:
    f1, fpr = metrics.get("heldout_f1"), metrics.get("heldout_fpr")
    if f1 is None or fpr is None:
        missing = [k for k, v in (("heldout_f1", f1), ("heldout_fpr", fpr)) if v is None]
        return GateResult("quality", False, f"the run has no {' or '.join(missing)} metric")
    problems = []
    if f1 < settings.min_heldout_f1 - TOLERANCE:
        problems.append(
            f"held-out F1 {f1:.4f} is below the minimum {settings.min_heldout_f1:.4f} "
            f"(short by {settings.min_heldout_f1 - f1:.4f})"
        )
    if fpr > settings.max_heldout_fpr + TOLERANCE:
        problems.append(
            f"held-out FPR {fpr:.4%} is above the maximum {settings.max_heldout_fpr:.4%} "
            f"(over by {fpr - settings.max_heldout_fpr:.4%})"
        )
    details = {
        "heldout_f1": f1,
        "min_heldout_f1": settings.min_heldout_f1,
        "heldout_fpr": fpr,
        "max_heldout_fpr": settings.max_heldout_fpr,
    }
    if problems:
        return GateResult("quality", False, "; ".join(problems), details)
    return GateResult(
        "quality",
        True,
        f"held-out F1 {f1:.4f} >= {settings.min_heldout_f1:.4f} and "
        f"FPR {fpr:.4%} <= {settings.max_heldout_fpr:.4%}",
        details,
    )


def same_benchmark(candidate_tags: Mapping[str, str], champion_tags: Mapping[str, str]) -> bool:
    """True if both runs were evaluated on the same held-out features and parser,
    so their logged held-out metrics can be compared directly."""
    keys = ("dvc_md5_features_heldout", "parser_version")
    return all(
        candidate_tags.get(k) not in MISSING and candidate_tags.get(k) == champion_tags.get(k)
        for k in keys
    )


def champion_gate(score: ChampionScore | None, settings: GateSettings) -> GateResult:
    if score is None:
        return GateResult("champion", True, "no champion: quality gate only", {"path": "none"})
    required = score.champion_f1 + settings.min_champion_improvement
    margin = score.candidate_f1 - score.champion_f1
    details = {
        "champion_version": score.version,
        "candidate_f1": score.candidate_f1,
        "champion_f1": score.champion_f1,
        "min_improvement": settings.min_champion_improvement,
        "path": score.path,
        **({"note": score.note} if score.note else {}),
    }
    compared = (
        f"candidate held-out F1 {score.candidate_f1:.4f} vs champion v{score.version} "
        f"{score.champion_f1:.4f} (needs >= {required:.4f}; compared on {score.path}"
        + (f": {score.note}" if score.note else "")
        + ")"
    )
    if score.candidate_f1 < required - TOLERANCE:
        return GateResult(
            "champion", False, f"{compared}: short by {required - score.candidate_f1:.4f}", details
        )
    verdict = "a tie, which passes" if abs(margin) <= TOLERANCE else f"better by {margin:.4f}"
    return GateResult("champion", True, f"{compared}: {verdict}", details)


def reproducibility_gate(tags: Mapping[str, str]) -> GateResult:
    """Refuses runs trained from uncommitted changes, except pipeline-generated ones.

    In the Airflow pipeline each task reruns its stages in a fresh clone, and DVC
    rewrites dvc.lock: expected output, so dvc.lock differs from the commit. Its
    data hashes are tags on the run and the file itself is a run artifact, so
    that change loses no lineage. Any other change, code included, still fails
    (`pipeline_generated` is the rule).
    """
    sha, dirty = tags.get("git_sha"), tags.get("git_dirty")
    changes = _changes(tags.get("git_changes"))
    details = {"git_sha": sha, "git_dirty": dirty, "git_changes": changes}
    if sha in MISSING:
        return GateResult(
            "reproducibility", False, "the run has no git commit (git_sha is missing)", details
        )
    if dirty == "false":
        return GateResult("reproducibility", True, f"trained from clean commit {sha[:7]}", details)
    if dirty == "true" and changes and all(pipeline_generated(c) for c in changes):
        return GateResult(
            "reproducibility",
            True,
            f"trained from commit {sha[:7]}; the only change is {', '.join(changes)} "
            "(pipeline output; its data hashes are in the tags)",
            details,
        )
    listed = f": {', '.join(c for c in changes if not pipeline_generated(c))}" if changes else ""
    return GateResult(
        "reproducibility",
        False,
        f"the run was trained from uncommitted changes (git_dirty={dirty}{listed}) on commit "
        f"{sha[:7]}: commit, then retrain",
        details,
    )


def _changes(raw: str | None) -> list[str] | None:
    """The `git_changes` tag (a JSON list), or None when missing or unreadable."""
    if raw in MISSING:
        return None
    try:
        value = json.loads(raw)
    except ValueError:
        return None
    return [str(v) for v in value] if isinstance(value, list) else None


def lineage_gate(tags: Mapping[str, str]) -> GateResult:
    missing = [t for t in REQUIRED_TAGS if tags.get(t) in MISSING]
    if missing:
        return GateResult(
            "lineage",
            False,
            f"missing lineage tags: {', '.join(missing)}",
            {"missing": missing},
        )
    return GateResult(
        "lineage", True, f"all {len(REQUIRED_TAGS)} lineage tags present", {"missing": []}
    )


def run_gates(
    metrics: Mapping[str, float],
    tags: Mapping[str, str],
    champion: ChampionScore | None,
    settings: GateSettings,
) -> list[GateResult]:
    return [
        quality_gate(metrics, settings),
        champion_gate(champion, settings),
        reproducibility_gate(tags),
        lineage_gate(tags),
    ]


def report(run_id: str, results: list[GateResult], settings: GateSettings) -> dict:
    """The gate report logged with the run (JSON-ready)."""
    return {
        "run_id": run_id,
        "result": "pass" if all(r.passed for r in results) else "fail",
        "settings": asdict(settings),
        "gates": {
            r.gate: {"status": r.status, "reason": r.reason, "details": r.details} for r in results
        },
    }
