"""Load the one assigned model version, check it, and keep its state.

Loading runs in a background thread at startup. The steps, in order:

1. resolve `models:/<name>/<version>` in the registry (a version number, never an alias);
2. check that the version's training run passed the gates (`gate_result=pass`);
3. download it and check that its bundled scoring code is the code this image
   runs (the API process has already imported `log_anomaly`, so the image's copy
   is what scores; it must be identical, or training and serving could differ);
4. load it with pickle loading off (the stage 4 skops model; no pickle is needed);
5. a warm-up prediction on the model's own input example;
6. record run_id, parser_version, threshold and loaded_at.

Only then is the state "ready". Until then the API isn't ready (no traffic).

Every failure is retried, in the background, with exponential backoff (5 s,
doubling, at most 2 minutes by default): the state is "retrying", with the
last error and the next try in the reason. That covers what fixes itself (the
registry unreachable, or a version pinned in Git before training has
registered it: a new account) and what needs a person (gates not passed, a code
mismatch): the pod stays up and not ready, and loads as soon as the cause is
gone, with no restart. Only with a limit on attempts (load_attempts > 0, for
tests) does it end "failed".
"""

from __future__ import annotations

import hashlib
import logging
import math
import os
import shutil
import tempfile
import threading
import time
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path, PureWindowsPath

import log_anomaly
from log_anomaly.api.settings import Settings
from log_anomaly.packaging import MODEL_CODE_FILES
from log_anomaly.serving_model import OUTPUT_COLUMNS

log = logging.getLogger("log_anomaly.api")


def scoring_files(package: Path) -> list[str]:
    """The modules that turn raw lines into scores (MODEL_CODE_FILES, as files), except
    the package's __init__.py (only its version string). The model's bundled
    copies must be byte-identical to the ones this process imports."""
    files = []
    for entry in MODEL_CODE_FILES:
        if entry == "__init__.py":
            continue
        if (package / entry).is_dir():
            files += sorted(
                p.relative_to(package).as_posix() for p in (package / entry).rglob("*.py")
            )
        else:
            files.append(entry)
    return files


class LoadRefused(Exception):
    """The assigned version can't be served as it is (it's still retried: a person may
    fix the cause, and the pod then loads it without a restart)."""


def backoff(attempt: int, first: float, most: float) -> float:
    """Seconds before the next try after `attempt` failures: first, doubling, at most `most`."""
    return min(first * 2 ** (attempt - 1), most) if attempt < 64 else most


@dataclass
class LoadedModel:
    name: str
    version: str
    run_id: str
    parser_version: str
    threshold: float
    loaded_at: str
    load_seconds: float
    pyfunc: object

    def info(self) -> dict:
        return {
            "name": self.name,
            "version": self.version,
            "run_id": self.run_id,
            "parser_version": self.parser_version,
            "threshold": self.threshold,
            "loaded_at": self.loaded_at,
            "load_seconds": self.load_seconds,
        }


def _sha256(path: Path) -> str | None:
    return hashlib.sha256(path.read_bytes()).hexdigest() if path.is_file() else None


def check_scoring_code(model_dir: Path) -> None:
    """The model's bundled scoring code must equal the code this process runs."""
    bundled = model_dir / "code" / "log_anomaly"
    installed = Path(log_anomaly.__file__).parent
    files = sorted(set(scoring_files(installed)) | set(scoring_files(bundled)))
    different = [f for f in files if _sha256(bundled / f) != _sha256(installed / f)]
    if different:
        raise LoadRefused(
            "the model's scoring code differs from this image's "
            f"({', '.join(different)}): serve it with an image built from the same code"
        )


def normalise_model_code_path(model_dir: Path) -> str | None:
    """Make a model logged on Windows loadable on Linux; returns the old path if changed.

    MLflow records the absolute path the model code was saved from
    (`model_code_path`) and loads `<model dir>/basename(path)`. On Linux,
    basename() doesn't split a Windows path (C:\\...\\pyfunc_model.py), so a
    model trained on Windows can't be found. Only this downloaded copy of the
    MLmodel file changes (to the bare file name); the registry and the model's
    files are untouched.
    """
    import yaml

    mlmodel = model_dir / "MLmodel"
    conf = yaml.safe_load(mlmodel.read_text(encoding="utf-8"))
    pyfunc = conf.get("flavors", {}).get("python_function", {})
    path = pyfunc.get("model_code_path")
    if not path or "\\" not in path:
        return None
    pyfunc["model_code_path"] = PureWindowsPath(path).name
    mlmodel.write_text(yaml.safe_dump(conf, sort_keys=False), encoding="utf-8")
    return path


def load_model(settings: Settings, client) -> LoadedModel:
    """Steps 1 to 6. Raises LoadRefused (or an MLflow error) if the version can't be served."""
    import mlflow
    from mlflow.models import Model

    os.environ["MLFLOW_ALLOW_PICKLE_DESERIALIZATION"] = "false"
    start = time.perf_counter()
    name, version = settings.model_name, settings.model_version

    mv = client.get_model_version(name, version)  # 404 -> RESOURCE_DOES_NOT_EXIST
    if mv.status != "READY":
        raise LoadRefused(f"{name} v{version} is not ready in the registry ({mv.status})")
    run = client.get_run(mv.run_id)
    gate = run.data.tags.get("gate_result")
    if gate != "pass":
        raise LoadRefused(
            f"{name} v{version}: its run {mv.run_id} has gate_result={gate or 'missing'}; "
            "only versions whose run passed the gates are served"
        )

    parent = Path(tempfile.mkdtemp(prefix=f"model-v{version}-", dir=settings.model_download_dir))
    local = Path(
        mlflow.artifacts.download_artifacts(
            artifact_uri=f"models:/{name}/{version}", dst_path=str(parent)
        )
    )
    check_scoring_code(local)
    if normalise_model_code_path(local):  # the path itself isn't logged: it names a user folder
        # models trained since packaging.save_model/log_model record a portable
        # path; this fallback is for older versions (v1 was trained on Windows)
        log.warning(
            "%s v%s records a Windows model_code_path (logged before the portable-path "
            "fix): read as its file name",
            name, version,
        )  # fmt: skip
    pyfunc = mlflow.pyfunc.load_model(str(local))

    example = Model.load(str(local)).load_input_example(str(local))
    if example is None:
        raise LoadRefused(f"{name} v{version} has no input example to warm up with")
    out = pyfunc.predict(example)
    if list(out.columns) != OUTPUT_COLUMNS or out.empty:
        raise LoadRefused(f"warm-up: unexpected output {list(out.columns)}, {len(out)} rows")
    if not all(math.isfinite(s) for s in out["score"]):
        raise LoadRefused("warm-up: the model returned a score that isn't finite")

    model = pyfunc.unwrap_python_model()
    parser_version, threshold = model.parser.version, float(model.threshold)
    for tag, loaded in (("parser_version", parser_version), ("threshold", threshold)):
        registered = mv.tags.get(tag)
        if registered is not None and type(loaded)(registered) != loaded:
            raise LoadRefused(
                f"the loaded {tag} {loaded} differs from the version tag {registered}"
            )

    shutil.rmtree(parent, ignore_errors=True)  # everything needed is in memory now
    return LoadedModel(
        name=name,
        version=version,
        run_id=mv.run_id,
        parser_version=parser_version,
        threshold=threshold,
        loaded_at=datetime.now(UTC).isoformat(timespec="seconds"),
        load_seconds=round(time.perf_counter() - start, 3),
        pyfunc=pyfunc,
    )


class ModelLoader:
    """The model's state: "loading", "retrying" (with the last error), then "ready";
    "failed" only when a limit on attempts runs out."""

    def __init__(self, settings: Settings, client=None, on_ready=None, sleep=None):
        self.settings = settings
        self._client = client
        self._on_ready = on_ready
        self._sleep = sleep or self._wait_or_stop
        self.status = "loading"
        self.reason = f"loading {settings.model_name} v{settings.model_version}"
        self.model: LoadedModel | None = None
        self.attempts = 0
        self._done = threading.Event()
        self._stop = threading.Event()

    @property
    def ready(self) -> bool:
        return self.status == "ready"

    def start(self) -> None:
        threading.Thread(target=self.run, name="model-loader", daemon=True).start()

    def wait(self, timeout: float | None = None) -> bool:
        return self._done.wait(timeout)

    def _wait_or_stop(self, seconds: float) -> None:
        self._stop.wait(seconds)  # returns at once on stop()

    def stop(self) -> None:
        """End the retries (process shutdown)."""
        self._stop.set()

    def run(self) -> None:
        from mlflow import MlflowClient

        client = self._client or MlflowClient()
        limit = self.settings.load_attempts  # 0: no limit
        try:
            while not self._stop.is_set():
                self.attempts += 1
                try:
                    model = load_model(self.settings, client)
                except Exception as exc:  # every failure is reported, then retried
                    reason = f"{type(exc).__name__}: {exc}".strip()[:500]
                    if limit and self.attempts >= limit:
                        self.status, self.reason = "failed", reason
                        log.error("model not loaded after %d attempts, not ready: %s",
                                  self.attempts, reason)  # fmt: skip
                        return
                    wait = backoff(
                        self.attempts,
                        self.settings.load_retry_seconds,
                        self.settings.load_retry_max_seconds,
                    )
                    self.status = "retrying"
                    self.reason = f"attempt {self.attempts} failed, next in {wait:g} s: {reason}"
                    log.warning("model load %s", self.reason)
                    self._sleep(wait)
                    continue
                self.model, self.status, self.reason = model, "ready", "ready"
                log.info(
                    "model %s v%s ready in %.1f s after %d attempt(s) (run %s, parser %s, "
                    "threshold %.4f)",
                    model.name, model.version, model.load_seconds, self.attempts, model.run_id,
                    model.parser_version, model.threshold,
                )  # fmt: skip
                if self._on_ready:
                    self._on_ready(model)
                return
        finally:
            self._done.set()
