"""Feature drift (Evidently), on hdfs_replay records only, per served version.

The reference is a fixed sample of the **training features of the version being
served**: its run's `dvc_md5_features_train` tag names the file in the DVC
remote (`files/md5/<2>/<30>`), which is downloaded once and cached. No DVC
install is needed: a DVC remote is content-addressed.

Each feature is tested with PSI (`drift_method`): higher means more drift, on the
same scale for every feature, so the top features can be ranked. A feature has
drifted at PSI >= `drift_feature_threshold`. Below `drift_min_groups` records
the result is "insufficient data", never a share of 0.
"""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path

import pandas as pd

from log_anomaly.monitoring.window import FEATURE_PREFIX

log = logging.getLogger("log_anomaly.monitor")


@dataclass(frozen=True)
class DriftResult:
    model_version: str
    groups: int
    sufficient: bool
    share: float | None = None  # drifted features / features
    drifted: int | None = None
    scores: dict[str, float] = field(default_factory=dict)  # feature -> PSI

    def top(self, n: int = 5) -> list[tuple[str, float]]:
        return sorted(self.scores.items(), key=lambda kv: -kv[1])[:n]


def dvc_key(md5: str, prefix: str = "") -> str:
    """Where DVC 3 keeps a file in its remote."""
    md5 = md5.removesuffix(".dir")
    return f"{prefix.strip('/') + '/' if prefix.strip('/') else ''}files/md5/{md5[:2]}/{md5[2:]}"


class References:
    """The reference sample for each training-features file (by its md5), cached."""

    def __init__(self, store, bucket: str, prefix: str, cache_dir: Path, rows: int, seed: int):
        self.store, self.bucket, self.prefix = store, bucket, prefix
        self.cache_dir, self.rows, self.seed = Path(cache_dir), rows, seed
        self._samples: dict[str, pd.DataFrame] = {}

    def get(self, md5: str, columns: tuple[str, ...]) -> pd.DataFrame:
        if md5 not in self._samples:
            path = self.cache_dir / f"{md5}.parquet"
            if not path.exists():
                self.cache_dir.mkdir(parents=True, exist_ok=True)
                body = self.store.get(self.bucket, dvc_key(md5, self.prefix))
                tmp = path.with_suffix(".part")
                tmp.write_bytes(body)
                tmp.replace(path)
                log.info("reference %s downloaded (%d bytes)", md5[:8], len(body))
            self._samples[md5] = self._sample(path, columns)
        return self._samples[md5]

    def _sample(self, path: Path, columns: tuple[str, ...]) -> pd.DataFrame:
        """Sample on the Arrow table and convert only the sample to pandas.

        The training features are a few hundred thousand rows: converting them
        all to pandas before sampling doubled the peak, and Arrow's pool kept
        the memory afterwards, so it is handed back once the sample is taken.
        """
        import numpy as np
        import pyarrow as pa
        import pyarrow.parquet as pq

        table = pq.read_table(path, columns=list(columns))
        n = min(self.rows, table.num_rows)
        rows = np.random.default_rng(self.seed).choice(table.num_rows, size=n, replace=False)
        sample = table.take(pa.array(np.sort(rows))).to_pandas()
        del table
        pa.default_memory_pool().release_unused()
        return sample


def current_features(records: pd.DataFrame, columns: tuple[str, ...]) -> pd.DataFrame:
    """The records' feature vectors as a frame (a missing feature counts as 0)."""
    frame = records.reindex(columns=[FEATURE_PREFIX + c for c in columns])
    frame = frame.fillna(0).astype("int64")
    frame.columns = list(columns)
    return frame.reset_index(drop=True)


def evidently_drift(
    reference: pd.DataFrame, current: pd.DataFrame, method: str, threshold: float
) -> tuple[float, int, dict[str, float]]:
    """(share of drifted features, how many, PSI per feature), via Evidently."""
    from evidently import DataDefinition, Dataset, Report
    from evidently.presets import DataDriftPreset

    columns = list(reference.columns)
    definition = DataDefinition(numerical_columns=columns)
    report = Report([DataDriftPreset(columns=columns, method=method, threshold=threshold)])
    snapshot = report.run(
        Dataset.from_pandas(current[columns], data_definition=definition),
        Dataset.from_pandas(reference, data_definition=definition),
    )
    metrics = snapshot.dict()["metrics"]
    summary = metrics[0]["value"]  # DriftedColumnsCount: {count, share}
    scores = {}
    for m in metrics[1:]:  # ValueDrift, one per feature
        column = (m.get("config") or {}).get("column")
        if column is None:
            column = m["metric_name"].split("column=", 1)[1].split(",", 1)[0]
        scores[column] = float(m["value"])
    return float(summary["share"]), int(summary["count"]), scores


def drift(
    model_version: str,
    records: pd.DataFrame,
    reference: pd.DataFrame | None,
    columns: tuple[str, ...],
    min_groups: int,
    method: str = "psi",
    threshold: float = 0.1,
) -> DriftResult:
    """Drift of one version's hdfs_replay records against its reference."""
    n = len(records)
    if n < min_groups or reference is None:
        return DriftResult(model_version, n, sufficient=False)
    share, count, scores = evidently_drift(
        reference, current_features(records, columns), method, threshold
    )
    return DriftResult(model_version, n, True, share, count, scores)
