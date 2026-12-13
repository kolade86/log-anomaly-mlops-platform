"""The gates as pure functions: pass, fail and the edges."""

import json

import pytest
import yaml

from conftest import ROOT
from log_anomaly.registry.gates import (
    DVC_OUTPUTS,
    REQUIRED_TAGS,
    ChampionScore,
    GateSettings,
    champion_gate,
    lineage_gate,
    pipeline_generated,
    quality_gate,
    report,
    reproducibility_gate,
    run_gates,
    same_benchmark,
)

SETTINGS = GateSettings(min_heldout_f1=0.50, max_heldout_fpr=0.01, min_champion_improvement=0.0)
TAGS = {
    "git_sha": "0123456789abcdef0123456789abcdef01234567",
    "git_dirty": "false",
    "dvc_md5_features_train": "a" * 32,
    "dvc_md5_features_heldout": "b" * 32,
    "dvc_md5_parser": "c" * 32 + ".dir",
    "parser_version": "3a9ebcec2e195f80",
    "feature_columns_sha256": "d" * 64,
    "threshold": "0.6893409208003471",
}


def test_settings_from_params():
    params = {"gate": {"min_heldout_f1": 0.5, "max_heldout_fpr": 0.01}}
    assert GateSettings.from_params(params) == SETTINGS  # improvement defaults to 0.0


# quality


def test_quality_passes():
    r = quality_gate({"heldout_f1": 0.536, "heldout_fpr": 0.0009}, SETTINGS)
    assert r.passed and r.status == "pass"
    assert "0.5360 >= 0.5000" in r.reason


def test_quality_passes_exactly_at_both_thresholds():
    assert quality_gate({"heldout_f1": 0.50, "heldout_fpr": 0.01}, SETTINGS).passed


def test_quality_fails_on_f1_with_the_shortfall():
    r = quality_gate({"heldout_f1": 0.412, "heldout_fpr": 0.001}, SETTINGS)
    assert not r.passed
    assert "held-out F1 0.4120 is below the minimum 0.5000 (short by 0.0880)" in r.reason
    assert "FPR" not in r.reason


def test_quality_fails_on_fpr_alone():
    r = quality_gate({"heldout_f1": 0.9, "heldout_fpr": 0.0125}, SETTINGS)
    assert not r.passed
    assert "FPR 1.2500% is above the maximum 1.0000% (over by 0.2500%)" in r.reason


def test_quality_reports_both_failures():
    r = quality_gate({"heldout_f1": 0.1, "heldout_fpr": 0.2}, SETTINGS)
    assert "short by" in r.reason and "over by" in r.reason


def test_quality_fails_without_metrics():
    r = quality_gate({"heldout_f1": 0.9}, SETTINGS)
    assert not r.passed and "heldout_fpr" in r.reason


# champion


def test_no_champion_means_quality_gate_only():
    r = champion_gate(None, SETTINGS)
    assert r.passed and r.reason == "no champion: quality gate only"


def test_a_tie_passes():
    r = champion_gate(ChampionScore("1", 0.536, 0.536, "logged metrics"), SETTINGS)
    assert r.passed and "a tie, which passes" in r.reason


def test_better_passes_and_worse_fails_with_the_shortfall():
    better = champion_gate(ChampionScore("1", 0.536, 0.600, "logged metrics"), SETTINGS)
    assert better.passed and "better by 0.0640" in better.reason
    worse = champion_gate(ChampionScore("1", 0.536, 0.500, "logged metrics"), SETTINGS)
    assert not worse.passed and "short by 0.0360" in worse.reason
    assert worse.details["champion_version"] == "1"


def test_required_improvement_exactly_met_passes():
    settings = GateSettings(min_champion_improvement=0.05)
    # 0.5 + 0.05 isn't exactly 0.55 in floating point; the tolerance absorbs that
    assert champion_gate(ChampionScore("3", 0.5, 0.55, "re-scored"), settings).passed
    assert not champion_gate(ChampionScore("3", 0.5, 0.549, "re-scored"), settings).passed


def test_the_comparison_path_is_recorded():
    r = champion_gate(ChampionScore("2", 0.5, 0.6, "re-scored", "champion re-scored"), SETTINGS)
    assert r.details["path"] == "re-scored"
    assert "compared on re-scored: champion re-scored" in r.reason


def test_same_benchmark_needs_the_same_heldout_and_parser():
    assert same_benchmark(TAGS, dict(TAGS))
    assert not same_benchmark(TAGS, {**TAGS, "dvc_md5_features_heldout": "e" * 32})
    assert not same_benchmark(TAGS, {**TAGS, "parser_version": "ffff"})
    missing = {k: v for k, v in TAGS.items() if k != "parser_version"}
    assert not same_benchmark(missing, missing)  # unknown on both sides isn't "the same"


# reproducibility


def test_reproducibility_passes_on_a_clean_commit():
    r = reproducibility_gate(TAGS)
    assert r.passed and "clean commit 0123456" in r.reason


@pytest.mark.parametrize("dirty", ["true", "unknown", None])
def test_reproducibility_refuses_a_dirty_or_unknown_tree(dirty):
    tags = {**TAGS, "git_dirty": dirty}
    r = reproducibility_gate(tags)
    assert not r.passed and "uncommitted changes" in r.reason


@pytest.mark.parametrize("sha", ["unknown", "", None])
def test_reproducibility_refuses_a_missing_commit(sha):
    r = reproducibility_gate({**TAGS, "git_sha": sha})
    assert not r.passed and "git_sha is missing" in r.reason


# lineage


def test_lineage_complete():
    assert lineage_gate(TAGS).passed


@pytest.mark.parametrize("tag", REQUIRED_TAGS)
def test_lineage_refuses_any_missing_tag(tag):
    r = lineage_gate({k: v for k, v in TAGS.items() if k != tag})
    assert not r.passed and r.details["missing"] == [tag]


def test_lineage_treats_unknown_as_missing():
    r = lineage_gate({**TAGS, "git_sha": "unknown", "threshold": ""})
    assert r.details["missing"] == ["git_sha", "threshold"]


# the report


def test_report_lists_every_gate():
    results = run_gates({"heldout_f1": 0.6, "heldout_fpr": 0.001}, TAGS, None, SETTINGS)
    rep = report("run1", results, SETTINGS)
    assert rep["result"] == "pass"
    assert list(rep["gates"]) == ["quality", "champion", "reproducibility", "lineage"]
    assert rep["settings"]["min_heldout_f1"] == 0.5
    dirty = run_gates(
        {"heldout_f1": 0.6, "heldout_fpr": 0.001}, {**TAGS, "git_dirty": "true"}, None, SETTINGS
    )
    assert report("run1", dirty, SETTINGS)["result"] == "fail"


# reproducibility: pipeline-generated changes pass (dvc.lock, DVC outputs)


def test_a_changed_dvc_lock_alone_passes():
    tags = {**TAGS, "git_dirty": "true", "git_changes": '["dvc.lock"]'}
    r = reproducibility_gate(tags)
    assert r.passed and "the only change is dvc.lock" in r.reason
    assert r.details["git_changes"] == ["dvc.lock"]


def test_dvc_lock_and_dvc_outputs_together_pass():
    changes = '["dvc.lock", "artifacts/model/MLmodel", "data/features/train.parquet"]'
    r = reproducibility_gate({**TAGS, "git_dirty": "true", "git_changes": changes})
    assert r.passed


def test_the_eks_failure_is_fixed_end_to_end():
    """Airflow run manual__2026-12-13T01:02:18: dvc.lock was read as "vc.lock"."""
    from log_anomaly.training.train import changed_paths

    changes = changed_paths(" M dvc.lock\n")
    assert changes == ["dvc.lock"]
    tags = {**TAGS, "git_dirty": "true", "git_changes": json.dumps(changes)}
    assert reproducibility_gate(tags).passed


@pytest.mark.parametrize(
    ("path", "generated"),
    [
        ("dvc.lock", True),
        ("artifacts/model", True),
        ("artifacts/model/", True),
        ("artifacts/model/MLmodel", True),
        ("data/splits/blocks.csv", True),
        ("vc.lock", False),
        ("src/dvc.lock", False),
        ("dvc.yaml", False),
        ("params.yaml", False),
        ("data/raw.dvc", False),  # a data change you make: commit it
        ("artifacts/model_notes.py", False),
        ("src/log_anomaly/training/train.py", False),
    ],
)
def test_pipeline_generated(path, generated):
    assert pipeline_generated(path) is generated


def test_dvc_outputs_match_dvc_yaml():
    stages = yaml.safe_load((ROOT / "dvc.yaml").read_text(encoding="utf-8"))["stages"]
    declared = {
        path
        for stage in stages.values()
        for key in ("outs", "metrics", "plots")
        for out in stage.get(key, [])
        for path in ([out] if isinstance(out, str) else list(out))
    }
    assert set(DVC_OUTPUTS) == declared


@pytest.mark.parametrize(
    "changes",
    [
        '["dvc.lock", "src/log_anomaly/training/evaluate.py"]',  # a code change too
        '["dvc.lock", "scripts/promote.py"]',
        '["src/log_anomaly/training/evaluate.py"]',
        '["params.yaml"]',
        '["dvc.lock", "f1.py", "... and 20 more"]',  # truncated
    ],
)
def test_any_other_change_still_fails(changes):
    r = reproducibility_gate({**TAGS, "git_dirty": "true", "git_changes": changes})
    assert not r.passed and "uncommitted changes" in r.reason
    assert "dvc.lock" not in r.reason.split("(git_dirty=true")[1]  # lists only the others


@pytest.mark.parametrize("changes", [None, "unknown", "not json", '{"a": 1}', "[]"])
def test_dirty_without_a_readable_list_of_changes_fails(changes):
    r = reproducibility_gate({**TAGS, "git_dirty": "true", "git_changes": changes})
    assert not r.passed
