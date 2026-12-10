"""Saving and logging the served model: what goes into it, and a portable MLmodel.

Two fixes over plain `serving_model.pyfunc_kwargs` + `mlflow.pyfunc.log_model`:

- **Only the scoring code is bundled** (`MODEL_CODE_FILES`), not the whole
  package: the API, training and orchestration code don't belong in a model.
  The train stage depends on exactly these files (plus the training code and
  this module), and the API checks that its own copies are byte-identical.
- **The model-code file is recorded by its name.** MLflow stores the absolute
  path it was saved from (`model_code_path`) and loads
  `<model dir>/basename(path)`; on Linux, basename() doesn't split a Windows
  path, so a model saved on Windows couldn't load there. The file is at the
  model's root either way.

This module isn't bundled with the model, so changing it never makes a
registered version unservable. (`serving_model.py` is bundled and checked, so
it's left byte-identical: `pyfunc_kwargs` can move here the next time the
scoring code changes anyway.)
"""

from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import mlflow.pyfunc
import yaml

import log_anomaly
from log_anomaly import serving_model

# The package code bundled with the model: what turns raw lines into scores.
MODEL_CODE_FILES = (
    "__init__.py",
    "patterns.py",
    "pyfunc_model.py",
    "serving_model.py",
    "features",
    "parsing",
)


def pyfunc_kwargs(
    workdir: Path, parser_dir: Path, estimator, threshold: float, columns: list[str]
) -> dict:
    """serving_model.pyfunc_kwargs, bundling only MODEL_CODE_FILES."""
    kwargs = serving_model.pyfunc_kwargs(workdir, parser_dir, estimator, threshold, columns)
    code = Path(kwargs["code_paths"][0])
    shutil.rmtree(code)
    package = Path(log_anomaly.__file__).parent
    ignore = shutil.ignore_patterns("__pycache__")
    code.mkdir(parents=True)
    for entry in MODEL_CODE_FILES:
        if (package / entry).is_dir():
            shutil.copytree(package / entry, code / entry, ignore=ignore)
        else:
            shutil.copy2(package / entry, code / entry)
    return kwargs


def portable_model_code_path(model_dir: Path, mlflow_model=None) -> None:
    """Record the model-code file by its name in the saved model's MLmodel."""
    mlmodel = model_dir / "MLmodel"
    conf = yaml.safe_load(mlmodel.read_text(encoding="utf-8"))
    pyfunc = conf["flavors"]["python_function"]
    name = Path(str(pyfunc.get("model_code_path", "")).replace("\\", "/")).name
    if not name:
        return
    if mlflow_model is not None:  # Model.log saves this object again later
        mlflow_model.flavors["python_function"]["model_code_path"] = name
        mlflow_model.save(str(mlmodel))
    else:
        pyfunc["model_code_path"] = name
        mlmodel.write_text(yaml.safe_dump(conf, sort_keys=False), encoding="utf-8")


def _save_portable(path, mlflow_model=None, **kwargs) -> None:
    mlflow.pyfunc.save_model(path=path, mlflow_model=mlflow_model, **kwargs)
    portable_model_code_path(Path(path), mlflow_model)


# mlflow.pyfunc, saving with a portable model-code path (a flavor for Model.log)
PORTABLE_PYFUNC = SimpleNamespace(__name__="mlflow.pyfunc", save_model=_save_portable)


def save_model(path: Path, **kwargs) -> None:
    """mlflow.pyfunc.save_model with a portable model-code path."""
    _save_portable(str(path), **kwargs)


def log_model(name: str, **kwargs):
    """mlflow.pyfunc.log_model with a portable model-code path."""
    from mlflow.models import Model

    return Model.log(artifact_path=None, name=name, flavor=PORTABLE_PYFUNC, **kwargs)
