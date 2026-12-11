"""The monitor's settings, from environment variables (pydantic-settings).

The minimum-sample rules live here; the alert thresholds live in
monitoring/prometheus/rules/thresholds.yml.
"""

from __future__ import annotations

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict


class MonitorSettings(BaseSettings):
    model_config = SettingsConfigDict(extra="ignore", protected_namespaces=())

    monitor_interval: float = Field(60.0, gt=0)  # seconds between cycles
    monitor_window: float = Field(900.0, gt=0)  # seconds of capture each cycle looks at
    max_window_records: int = Field(500_000, gt=0)  # the newest kept, if more

    # the object store: capture and the DVC remote (credentials: AWS_* variables)
    s3_endpoint_url: str | None = None
    capture_bucket: str = "capture"
    dvc_bucket: str = "dvc"  # the DVC remote: s3://dvc, files/md5/<2>/<30>
    dvc_prefix: str = ""

    # the registry: each served version's run (benchmark F1, training features)
    mlflow_tracking_uri: str = "http://mlflow:5000"
    model_name: str = "log-anomaly-detector"

    # labels for live quality (blocks.csv: ground truth that "arrives later")
    labels_path: str = "/data/blocks.csv"
    # If set and labels_path doesn't exist: fetch blocks.csv by its hash (dvc.lock) from
    # the DVC remote into labels_path (on Kubernetes, where there's no host file to mount).
    labels_dvc_md5: str = ""

    # drift: Evidently, against a sample of the served version's training features
    reference_rows: int = Field(5_000, gt=0)
    reference_seed: int = 0
    drift_method: str = "psi"  # higher = more drift, the same scale for every feature
    drift_feature_threshold: float = Field(0.1, gt=0)  # a feature drifts at PSI >= this
    drift_min_groups: int = Field(500, gt=0)  # fewer: "insufficient data"

    # live quality
    quality_min_groups: int = Field(1_000, gt=0)
    quality_min_anomalies: int = Field(20, gt=0)

    # data quality
    oversized_group_lines: int = Field(10_000, gt=0)

    cache_dir: str = "/tmp/monitor-cache"
    port: int = 8080
