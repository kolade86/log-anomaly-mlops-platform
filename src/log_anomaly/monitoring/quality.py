"""Data quality (every source) and live model quality (hdfs_replay only)."""

from __future__ import annotations

import math
from dataclasses import dataclass
from pathlib import Path

import pandas as pd

from log_anomaly.monitoring import MODEL_SOURCE
from log_anomaly.monitoring.window import FEATURE_PREFIX


@dataclass(frozen=True)
class DataQuality:
    source: str
    groups: int
    lines: int
    unknown_lines: int
    empty_groups: int
    oversized_groups: int
    missing_features_groups: int  # records whose feature vector lacks expected columns

    @property
    def unknown_rate(self) -> float | None:
        return self.unknown_lines / self.lines if self.lines else None


def data_quality(
    records: pd.DataFrame, expected_columns: dict[str, tuple[str, ...]], oversized_lines: int
) -> list[DataQuality]:
    """Per source. `expected_columns` maps a model version to its feature columns
    (a version missing from it isn't checked for missing columns)."""
    out = []
    for source, part in records.groupby("source", sort=True, observed=True):
        out.append(
            DataQuality(
                source=str(source),
                groups=len(part),
                lines=int(part["n_lines"].sum()),
                unknown_lines=int(part["unknown_lines"].sum()),
                empty_groups=int((part["n_lines"] == 0).sum()),
                oversized_groups=int((part["n_lines"] > oversized_lines).sum()),
                missing_features_groups=_missing_features(part, expected_columns),
            )
        )
    return out


def _missing_features(part: pd.DataFrame, expected: dict[str, tuple[str, ...]]) -> int:
    """Records whose feature vector lacks one of its version's columns (a NaN cell)."""
    n = 0
    for version, rows in part.groupby("model_version", observed=True):
        columns = [FEATURE_PREFIX + c for c in expected.get(str(version), ())]
        if not columns:
            continue
        if any(c not in rows.columns for c in columns):
            n += len(rows)
        else:
            n += int(rows[columns].isna().any(axis=1).sum())
    return n


def model_records(records: pd.DataFrame) -> pd.DataFrame:
    """The only records drift and quality may see: the labelled hdfs_replay traffic."""
    return records[records["source"] == MODEL_SOURCE]


def load_labels(path: Path) -> pd.Series:
    """block ID -> 1 (anomaly) or 0 (normal), from blocks.csv."""
    df = pd.read_csv(path, usecols=["block_id", "label"], dtype=str)
    df = df[df["label"].isin(["Anomaly", "Normal"])]
    return pd.Series((df["label"] == "Anomaly").astype(int).to_numpy(), index=df["block_id"])


@dataclass(frozen=True)
class LiveQuality:
    model_version: str
    groups: int  # labelled predictions in the window
    anomalies: int
    unlabelled: int
    tp: int
    fp: int
    fn: int
    tn: int
    sufficient: bool
    benchmark_f1: float | None

    @property
    def precision(self) -> float:
        return self.tp / (self.tp + self.fp) if self.tp + self.fp else math.nan

    @property
    def recall(self) -> float:
        return self.tp / (self.tp + self.fn) if self.tp + self.fn else math.nan

    @property
    def f1(self) -> float:
        p, r = self.precision, self.recall
        return 2 * p * r / (p + r) if self.tp else 0.0

    @property
    def fpr(self) -> float:
        return self.fp / (self.fp + self.tn) if self.fp + self.tn else math.nan

    @property
    def f1_ratio(self) -> float | None:
        if not self.benchmark_f1:
            return None
        return self.f1 / self.benchmark_f1


def live_quality(
    records: pd.DataFrame,
    labels: pd.Series,
    benchmarks: dict[str, float | None],
    min_groups: int,
    min_anomalies: int,
) -> list[LiveQuality]:
    """Per model version, on hdfs_replay records only (any others are ignored)."""
    out = []
    model = model_records(records)
    for version, part in model.groupby("model_version", sort=True, observed=True):
        truth = part["id"].map(labels)
        labelled = part[truth.notna()]
        y, pred = truth[truth.notna()].astype(int), labelled["is_anomaly"].astype(bool)
        tp = int(((y == 1) & pred).sum())
        fp = int(((y == 0) & pred).sum())
        fn = int(((y == 1) & ~pred).sum())
        tn = int(((y == 0) & ~pred).sum())
        anomalies = tp + fn
        out.append(
            LiveQuality(
                model_version=str(version),
                groups=len(labelled),
                anomalies=anomalies,
                unlabelled=len(part) - len(labelled),
                tp=tp,
                fp=fp,
                fn=fn,
                tn=tn,
                sufficient=len(labelled) >= min_groups and anomalies >= min_anomalies,
                benchmark_f1=benchmarks.get(str(version)),
            )  # fmt: skip
        )
    return out
