"""Check an environment built with `pip install ".[serve]"` stays slim and works.

    python scripts/check_serve_deps.py

Fails if the training-side packages are installed (Drain3, DVC, Airflow, the
full MLflow package; mlflow-skinny is expected), or if the API can't be imported.
Run by CI in a clean virtualenv and inside the API image.
"""

import sys
from importlib.metadata import PackageNotFoundError, distribution

EXCLUDED = ("drain3", "dvc", "apache-airflow", "mlflow", "matplotlib", "pyarrow")
EXPECTED = (
    "boto3",
    "mlflow-skinny",
    "fastapi",
    "uvicorn",
    "prometheus-client",
    "pydantic-settings",
)


def installed(name: str) -> str | None:
    try:
        return distribution(name).version
    except PackageNotFoundError:
        return None


def main() -> int:
    problems = [f"{n} {installed(n)} is installed" for n in EXCLUDED if installed(n)]
    problems += [f"{n} is missing" for n in EXPECTED if not installed(n)]
    try:
        from log_anomaly.api.app import create_app  # noqa: F401
    except Exception as exc:  # report any import failure
        problems.append(f"the API doesn't import: {type(exc).__name__}: {exc}")
    for name in EXCLUDED:
        print(f"  {name:18} {installed(name) or 'not installed'}")
    for name in EXPECTED:
        print(f"  {name:18} {installed(name) or 'MISSING'}")
    if problems:
        print("FAIL: " + "; ".join(problems))
        return 1
    print("OK: the serve install has none of the excluded packages, and the API imports")
    return 0


if __name__ == "__main__":
    sys.exit(main())
