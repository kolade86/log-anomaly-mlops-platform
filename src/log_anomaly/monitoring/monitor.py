"""One monitor cycle: load the window, then data quality, drift and live quality.

Every part runs even if another fails. Each failure is counted
(`cycle_errors_total{part}`), and the cycle then doesn't count as a success, so
`MonitorStale` notices a monitor that keeps failing. Results are published
together at the end of the cycle.
"""

from __future__ import annotations

import json
import logging
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime
from pathlib import Path

import pandas as pd

from log_anomaly.monitoring import SOURCES
from log_anomaly.monitoring.drift import DriftResult, References, drift, dvc_key
from log_anomaly.monitoring.lineage import Registry, VersionInfo
from log_anomaly.monitoring.metrics import MonitorMetrics, Snapshot
from log_anomaly.monitoring.quality import (
    data_quality,
    live_quality,
    load_labels,
    model_records,
)
from log_anomaly.monitoring.settings import MonitorSettings
from log_anomaly.monitoring.window import CaptureWindow, empty_frame

log = logging.getLogger("log_anomaly.monitor")


def fetch_labels(settings: MonitorSettings, store) -> Path:
    """labels_path, downloaded first from the DVC remote if labels_dvc_md5 says so."""
    path = Path(settings.labels_path)
    if settings.labels_dvc_md5 and not path.exists():
        body = store.get(settings.dvc_bucket, dvc_key(settings.labels_dvc_md5, settings.dvc_prefix))
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(".part")
        tmp.write_bytes(body)
        tmp.replace(path)
        log.info("labels %s downloaded (%d bytes)", settings.labels_dvc_md5[:8], len(body))
    return path


class Monitor:
    def __init__(
        self,
        settings: MonitorSettings,
        window: CaptureWindow,
        registry: Registry,
        references: References,
        labels: Callable[[], pd.Series],
        metrics: MonitorMetrics,
    ):
        self.settings, self.window, self.registry = settings, window, registry
        self.references, self._labels_loader, self.metrics = references, labels, metrics
        self._labels: pd.Series | None = None
        self._stop = threading.Event()
        self.last: dict = {}

    @classmethod
    def from_settings(cls, settings: MonitorSettings, metrics: MonitorMetrics) -> Monitor:
        from log_anomaly.monitoring.window import S3Store

        store = S3Store(settings.s3_endpoint_url)
        return cls(
            settings,
            CaptureWindow(
                store, settings.capture_bucket, settings.monitor_window, settings.max_window_records
            ),
            Registry(settings.mlflow_tracking_uri, settings.model_name),
            References(
                store,
                settings.dvc_bucket,
                settings.dvc_prefix,
                Path(settings.cache_dir),
                settings.reference_rows,
                settings.reference_seed,
            ),
            lambda: load_labels(fetch_labels(settings, store)),
            metrics,
        )

    def labels(self) -> pd.Series:
        if self._labels is None:
            self._labels = self._labels_loader()
        return self._labels

    def _versions(self, records: pd.DataFrame) -> dict[str, VersionInfo]:
        infos = {}
        for version in sorted({str(v) for v in records["model_version"].dropna()}):
            try:
                infos[version] = self.registry.info(version)
            except Exception as exc:
                log.warning("version %s: no registry details (%s)", version, exc)
        return infos

    def cycle(self, now: datetime | None = None) -> dict:
        """Run one cycle and publish its metrics; returns a summary (also logged)."""
        start = time.perf_counter()
        now = now or datetime.now(UTC)
        s, snap, failed = self.settings, Snapshot(), []

        def fail(part: str, exc: Exception) -> None:
            failed.append(part)
            self.metrics.cycle_errors.labels(part).inc()
            log.exception("monitor: %s failed: %s", part, exc)

        try:
            records = self.window.load(now)
        except Exception as exc:
            fail("window", exc)
            records = empty_frame()
        infos = self._versions(records) if len(records) else {}
        snap.set("window_seconds", "The window each cycle looks at.", s.monitor_window)

        # data quality: every source, k8s_live included
        dq_out = []
        try:
            columns = {v: i.feature_columns for v, i in infos.items()}
            dq = {d.source: d for d in data_quality(records, columns, s.oversized_group_lines)}
            for source in SOURCES:
                d = dq.get(source)
                groups = d.groups if d else 0
                snap.set("window_groups", "Scored groups in the window.", groups, source=source)
                snap.set("window_lines", "Lines in the window.", d.lines if d else 0, source=source)
                if not d:
                    continue
                snap.set("window_unknown_lines", "Unknown lines in the window.",
                         d.unknown_lines, source=source)  # fmt: skip
                snap.set("unknown_line_rate", "Unknown lines / lines in the window.",
                         d.unknown_rate, source=source)  # fmt: skip
                snap.set("empty_groups", "Groups with no lines.", d.empty_groups, source=source)
                snap.set("oversized_groups", f"Groups over {s.oversized_group_lines} lines.",
                         d.oversized_groups, source=source)  # fmt: skip
                snap.set("missing_features_groups",
                         "Groups whose feature vector lacks expected columns.",
                         d.missing_features_groups, source=source)  # fmt: skip
                dq_out.append(d.__dict__ | {"unknown_rate": d.unknown_rate})
        except Exception as exc:
            fail("data_quality", exc)

        model = model_records(records)  # hdfs_replay only, from here on

        # drift, per version
        drift_out: list[DriftResult] = []
        try:
            for version, part in model.groupby("model_version", sort=True, observed=True):
                info = infos.get(str(version))
                reference = None
                if info and info.features_md5 and len(part) >= s.drift_min_groups:
                    reference = self.references.get(info.features_md5, info.feature_columns)
                result = drift(
                    str(version), part, reference, info.feature_columns if info else (),
                    s.drift_min_groups, s.drift_method, s.drift_feature_threshold,
                )  # fmt: skip
                drift_out.append(result)
                v = result.model_version
                snap.set("drift_groups", "hdfs_replay groups drift was computed on.",
                         result.groups, model_version=v)  # fmt: skip
                snap.set("drift_sufficient_data",
                         f"1 if the window has at least {s.drift_min_groups} hdfs_replay groups.",
                         int(result.sufficient), model_version=v)  # fmt: skip
                if not result.sufficient:
                    continue
                snap.set("drift_share", "Share of features that drifted from training.",
                         result.share, model_version=v)  # fmt: skip
                snap.set("drifted_features", "Features that drifted from training.",
                         result.drifted, model_version=v)  # fmt: skip
                for feature, score in result.scores.items():
                    snap.set("feature_drift_score", f"Drift score ({s.drift_method}) per feature.",
                             score, model_version=v, feature=feature)  # fmt: skip
        except Exception as exc:
            fail("drift", exc)

        # live quality, per version
        quality_out = []
        try:
            benchmarks = {v: i.benchmark_f1 for v, i in infos.items()}
            labels = self.labels() if len(model) else pd.Series(dtype=int)
            for q in live_quality(
                model, labels, benchmarks, s.quality_min_groups, s.quality_min_anomalies
            ):
                v = q.model_version
                snap.set("live_groups", "Labelled hdfs_replay predictions in the window.",
                         q.groups, model_version=v)  # fmt: skip
                snap.set("live_anomalies", "Labelled anomalies among them.",
                         q.anomalies, model_version=v)  # fmt: skip
                snap.set("live_quality_sufficient_data",
                         f"1 with at least {s.quality_min_groups} groups and "
                         f"{s.quality_min_anomalies} anomalies.",
                         int(q.sufficient), model_version=v)  # fmt: skip
                snap.set("benchmark_f1", "The version's held-out F1 (its gate benchmark).",
                         q.benchmark_f1, model_version=v)  # fmt: skip
                quality_out.append(
                    {
                        "model_version": v,
                        "groups": q.groups,
                        "anomalies": q.anomalies,
                        "sufficient": q.sufficient,
                        "precision": q.precision,
                        "recall": q.recall,
                        "f1": q.f1,
                        "fpr": q.fpr,
                        "benchmark_f1": q.benchmark_f1,
                        "f1_ratio": q.f1_ratio,
                    }  # fmt: skip
                )
                if not q.sufficient:
                    continue
                for name, value in (("precision", q.precision), ("recall", q.recall),
                                    ("f1", q.f1), ("fpr", q.fpr),
                                    ("f1_ratio", q.f1_ratio)):  # fmt: skip
                    snap.set(f"live_{name}", f"Live {name} on labelled hdfs_replay traffic.",
                             value, model_version=v)  # fmt: skip
        except Exception as exc:
            fail("quality", exc)

        elapsed = time.perf_counter() - start
        self.metrics.snapshot.publish(snap)
        self.metrics.cycle_seconds.set(elapsed)
        if not failed:
            self.metrics.last_success.set(time.time())
        self.last = {
            "event": "monitor_cycle",
            "at": now.isoformat(timespec="seconds"),
            "seconds": round(elapsed, 2),
            "records": len(records),
            "model_records": len(model),
            "failed": failed,
            "data_quality": dq_out,
            "drift": [
                {
                    "model_version": d.model_version,
                    "groups": d.groups,
                    "status": "ok" if d.sufficient else "insufficient data",
                    "share": d.share,
                    "drifted": d.drifted,
                    "top": d.top(5),
                }  # fmt: skip
                for d in drift_out
            ],
            "quality": [
                q | {"status": "ok" if q["sufficient"] else "insufficient data"}
                for q in quality_out
            ],
        }
        log.info(json.dumps(self.last, default=str))
        return self.last

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.cycle()
            except Exception:  # a bug in a cycle must not kill the loop
                log.exception("monitor cycle crashed")
            self._stop.wait(self.settings.monitor_interval)

    def stop(self) -> None:
        self._stop.set()
