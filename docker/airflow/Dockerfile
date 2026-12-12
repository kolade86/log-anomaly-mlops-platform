# Airflow 3 and the training pipeline, two images from one Airflow version. Built from
# the repo root:
#   docker compose build airflow-init            the Airflow image (the default target)
#   docker build --target pipeline -f docker/airflow/Dockerfile .
#                                                the task-pod image (KubernetesExecutor)
#
# AIRFLOW_VERSION is the only place the Airflow version is set: both images are built
# from it, so the task pods can't drift from the scheduler. The kind values'
# airflowVersion must equal it (infra_tests/deploy/test_kind_config.py checks).
ARG AIRFLOW_VERSION=3.4.0
ARG PYTHON_VERSION=3.12
ARG PYTHON_IMAGE=python:3.12.16-slim-trixie@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016

# --- pipeline: the task pods' image -------------------------------------------------
# Under Airflow 3 a task pod runs `python -m airflow.sdk.execution_time.execute_workload`:
# the task SDK, which needs apache-airflow-core, and the DAG's @task needs the standard
# provider. So this image has a minimal Airflow (core, task SDK, the standard and
# cncf.kubernetes providers, from the same constraints file as the Airflow image) and
# none of the 30 other providers, plus the pipeline's own virtualenv. The postgres
# provider brings the DB drivers (psycopg2, asyncpg): a task talks to the API server,
# not the DB, but Airflow core builds its (unused) engines from the chart's
# SQL_ALCHEMY_CONN on import, and that needs them.
# The amazon provider uploads a task's log to S3 when it ends (EKS: remote logging).
FROM ${PYTHON_IMAGE} AS pipeline
ARG AIRFLOW_VERSION
ARG PYTHON_VERSION
# git: every task clones the commit it runs (DVC needs it too). Not pinned: Debian
# drops superseded versions from its mirror, so a pin would break the next build.
# hadolint ignore=DL3008
RUN apt-get update \
 && apt-get install -y --no-install-recommends git \
 && rm -rf /var/lib/apt/lists/* \
 && useradd --uid 50000 --gid 0 --home-dir /home/airflow --create-home airflow
RUN python -m venv /opt/airflow-venv \
 && /opt/airflow-venv/bin/pip install --no-cache-dir \
      "apache-airflow==${AIRFLOW_VERSION}" \
      apache-airflow-providers-standard \
      apache-airflow-providers-cncf-kubernetes \
      apache-airflow-providers-postgres \
      apache-airflow-providers-amazon \
      --constraint "https://raw.githubusercontent.com/apache/airflow/constraints-${AIRFLOW_VERSION}/constraints-${PYTHON_VERSION}.txt"
# The pipeline's packages pin versions that differ from Airflow's constraints, so they
# keep their own virtualenv, at the path the DAG calls (as in the Airflow image).
COPY pyproject.toml README.md requirements-fit.txt /opt/pipeline-src/
COPY src /opt/pipeline-src/src
RUN python -m venv /opt/airflow/pipeline-venv \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir "/opt/pipeline-src[train]" \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir --no-deps \
      -r /opt/pipeline-src/requirements-fit.txt \
 && /opt/airflow-venv/bin/pip install --no-cache-dir --no-deps /opt/pipeline-src \
 && rm -rf /opt/pipeline-src
COPY dags /opt/airflow/dags
# only what a task writes belongs to it (a recursive chown would copy the venvs into a
# new layer: +1 GB); on kind these are emptyDir mounts anyway
RUN mkdir -p /opt/airflow/logs /opt/airflow/workspaces \
 && chown 50000:0 /opt/airflow /opt/airflow/logs /opt/airflow/workspaces \
 && chmod g+rwX /opt/airflow /opt/airflow/logs /opt/airflow/workspaces
ENV PATH=/opt/airflow-venv/bin:$PATH \
    AIRFLOW_HOME=/opt/airflow \
    AIRFLOW__CORE__LOAD_EXAMPLES=False \
    HOME=/home/airflow \
    PYTHONDONTWRITEBYTECODE=1
USER 50000
WORKDIR /opt/airflow

# --- airflow: the scheduler, API server and DAG processor (and compose) -------------
# Last, so it stays the default target (compose builds it).
FROM apache/airflow:${AIRFLOW_VERSION}-python${PYTHON_VERSION} AS airflow

# No example DAGs, even outside compose (the integrity test relies on it).
ENV AIRFLOW__CORE__LOAD_EXAMPLES=False

# Airflow's own environment stays exactly as built against its constraints file.
# The pipeline's packages (MLflow 3.18.1, pandas 3.1.2, pyarrow 26, DVC, Drain3)
# pin versions that differ from Airflow's constraints, so they get their own
# virtualenv, which the tasks call as subprocesses. The `train` extra brings
# MLflow, DVC and the rest (versions pinned in pyproject.toml).
COPY --chown=airflow:root pyproject.toml README.md requirements-fit.txt /opt/pipeline-src/
COPY --chown=airflow:root src /opt/pipeline-src/src
RUN python -m venv /opt/airflow/pipeline-venv \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir \
      "/opt/pipeline-src[train]" \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir --no-deps \
      -r /opt/pipeline-src/requirements-fit.txt

# The DAG imports log_anomaly.orchestration (stdlib and PyYAML only), so the
# package also goes into Airflow's environment, without its dependencies: nothing
# Airflow pinned is changed. The heavy modules are only ever run in the virtualenv.
RUN pip install --no-cache-dir --no-deps /opt/pipeline-src

COPY --chown=airflow:root dags /opt/airflow/dags
