# The monitor: data quality, drift (Evidently) and live quality from the
# prediction capture, plus the Alertmanager webhook receiver. Built from the
# repo root (compose.yaml sets the context):  docker compose build monitor
#
# Its own dependencies (requirements-monitor.txt: Evidently needs pandas 2),
# and the package without its core dependencies: the monitor never runs scoring
# code. The `test` stage runs the monitor's tests against exactly these
# dependencies (CI: docker build --target test).
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

FROM ${PYTHON_IMAGE} AS build
ENV PIP_DISABLE_PIP_VERSION_CHECK=1 PIP_NO_CACHE_DIR=1
COPY requirements-monitor.txt /src/
RUN python -m venv /opt/venv \
 && /opt/venv/bin/pip install -r /src/requirements-monitor.txt
COPY pyproject.toml README.md /src/
COPY src /src/src
RUN /opt/venv/bin/pip install --no-deps /src

FROM build AS test
COPY tests/monitoring /tests/monitoring
WORKDIR /tests
RUN /opt/venv/bin/pip install pytest==9.2.0 httpx2==2.18.1 \
 && /opt/venv/bin/python -m pytest -q -p no:cacheprovider \
      --confcutdir=/tests/monitoring /tests/monitoring

FROM build AS slim
RUN /opt/venv/bin/pip uninstall -y pip \
 && find /opt/venv -name __pycache__ -type d -prune -exec rm -rf {} +

FROM ${PYTHON_IMAGE}
RUN apt-get update \
 && apt-get upgrade -y --no-install-recommends \
 && rm -rf /var/lib/apt/lists/* \
 && python -m pip uninstall -y pip \
 && useradd --system --uid 10002 --no-create-home --home-dir /nonexistent \
      --shell /usr/sbin/nologin monitor
COPY --from=slim /opt/venv /opt/venv
# HOME and the reference cache go to /tmp: the only writable path when the root
# filesystem is read-only (compose mounts a tmpfs there)
ENV PATH=/opt/venv/bin:$PATH \
    PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    CACHE_DIR=/tmp/monitor-cache \
    DO_NOT_TRACK=1
USER 10002
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=20s --retries=3 \
  CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8080/health/live', timeout=2)"]
CMD ["python", "-m", "log_anomaly.monitoring"]
