"""What the monitor needs to know about a served version, from the registry.

Plain MLflow REST calls (no MLflow package in the monitor image). A version
never changes, so its details are cached.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from dataclasses import dataclass


@dataclass(frozen=True)
class VersionInfo:
    version: str
    run_id: str
    benchmark_f1: float | None  # the run's held-out F1 (the gate's benchmark)
    features_md5: str | None  # dvc_md5_features_train: its training features in the DVC remote
    feature_columns: tuple[str, ...]


def version_info(model_version: dict, run: dict) -> VersionInfo:
    """From the MLflow REST responses for the model version and its run."""
    data = run.get("data", {})
    tags = {t["key"]: t["value"] for t in data.get("tags", [])}
    metrics = {m["key"]: m["value"] for m in data.get("metrics", [])}
    columns = tuple(c for c in tags.get("feature_columns", "").split(",") if c)
    f1 = metrics.get("heldout_f1")
    return VersionInfo(
        version=str(model_version["version"]),
        run_id=model_version["run_id"],
        benchmark_f1=None if f1 is None else float(f1),
        features_md5=tags.get("dvc_md5_features_train"),
        feature_columns=columns,
    )


class Registry:
    def __init__(self, tracking_uri: str, model_name: str, timeout: float = 10.0):
        self.uri, self.name, self.timeout = tracking_uri.rstrip("/"), model_name, timeout
        self._cache: dict[str, VersionInfo] = {}

    def _get(self, path: str, **params) -> dict:
        url = f"{self.uri}/api/2.0/mlflow/{path}?{urllib.parse.urlencode(params)}"
        with urllib.request.urlopen(url, timeout=self.timeout) as resp:
            return json.loads(resp.read())

    def info(self, version: str) -> VersionInfo:
        if version not in self._cache:
            mv = self._get("model-versions/get", name=self.name, version=version)
            run = self._get("runs/get", run_id=mv["model_version"]["run_id"])
            self._cache[version] = version_info(mv["model_version"], run["run"])
        return self._cache[version]
