# The inference API. Built from the repo root (compose.yaml sets the context):
#   docker compose build api      (GIT_SHA from the environment, see compose.yaml)
# The image holds no model: the API loads its assigned version from the
# registry at startup, so a new model never needs a new image.
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY pyproject.toml README.md /src/
COPY src /src/src
# the package and the `serve` extra only: no training, DVC, Drain3, Airflow or
# full MLflow; then pip itself goes, as nothing installs at runtime
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install "/src[serve]" \
 && /opt/venv/bin/pip uninstall -y pip \
 && find /opt/venv -name __pycache__ -type d -prune -exec rm -rf {} +

FROM ${PYTHON_IMAGE}
# Debian's published fixes (OpenSSL, glibc, ...) since the base image was built;
# the base image's own pip isn't needed at runtime either
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip \
 && useradd --system --uid 10001 --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin api
COPY --from=build /opt/venv /opt/venv
ARG GIT_SHA=unknown
# HOME and the downloaded model go to /tmp: the only writable path when the
# root filesystem is read-only (compose mounts a tmpfs there)
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    MLFLOW_ALLOW_PICKLE_DESERIALIZATION=false \
    MLFLOW_DISABLE_AGENT_HINT=1 \
    GIT_SHA=${GIT_SHA}
USER 10001
EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=3s --start-period=10s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health/live', timeout=2)"]
CMD ["python", "-m", "log_anomaly.api"]
