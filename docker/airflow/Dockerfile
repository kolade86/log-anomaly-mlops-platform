# Airflow 3 (LocalExecutor) for the training pipeline. Built from the repo root:
#   docker compose build airflow-init    (compose.yaml sets the context)
FROM apache/airflow:3.4.0-python3.12

# No example DAGs, even outside compose (the integrity test relies on it).
ENV AIRFLOW__CORE__LOAD_EXAMPLES=False

# Versions the pipeline needs; keep in step with pyproject.toml and requirements-dev.txt.
ARG DVC_VERSION=3.67.1

# Airflow's own environment stays exactly as built against its constraints file.
# The pipeline's packages (MLflow 3.18.1, pandas 3.1.2, pyarrow 26, DVC, Drain3)
# pin versions that differ from Airflow's constraints, so they get their own
# virtualenv, which the tasks call as subprocesses.
COPY --chown=airflow:root pyproject.toml README.md requirements-fit.txt /opt/pipeline-src/
COPY --chown=airflow:root src /opt/pipeline-src/src
RUN python -m venv /opt/airflow/pipeline-venv \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir \
      /opt/pipeline-src "dvc[s3]==${DVC_VERSION}" \
 && /opt/airflow/pipeline-venv/bin/pip install --no-cache-dir --no-deps \
      -r /opt/pipeline-src/requirements-fit.txt

# The DAG imports log_anomaly.orchestration (stdlib and PyYAML only), so the
# package also goes into Airflow's environment, without its dependencies: nothing
# Airflow pinned is changed. The heavy modules are only ever run in the virtualenv.
RUN pip install --no-cache-dir --no-deps /opt/pipeline-src

COPY --chown=airflow:root dags /opt/airflow/dags
