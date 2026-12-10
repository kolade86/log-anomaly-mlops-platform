#!/usr/bin/env bash
# One login role and one database per application (MLflow, Airflow), separate
# from the admin user and from each other: they never share credentials.
#
# Postgres runs this once, when its volume is first created. It only creates
# what's missing, so it's also safe to run on an existing volume:
#   docker compose exec -u postgres postgres /docker-entrypoint-initdb.d/init-databases.sh
set -euo pipefail

create_app_db() {  # role, password, database
  psql -v ON_ERROR_STOP=1 --username "${POSTGRES_USER:-postgres}" --dbname postgres \
    -v role="$1" -v pw="$2" -v db="$3" <<'SQL'
SELECT format('CREATE ROLE %I LOGIN PASSWORD %L', :'role', :'pw')
  WHERE NOT EXISTS (SELECT FROM pg_roles WHERE rolname = :'role') \gexec
SELECT format('CREATE DATABASE %I OWNER %I', :'db', :'role')
  WHERE NOT EXISTS (SELECT FROM pg_database WHERE datname = :'db') \gexec
SELECT format('REVOKE ALL ON DATABASE %I FROM PUBLIC', :'db') \gexec
SQL
}

create_app_db "$MLFLOW_DB_USER" "$MLFLOW_DB_PASSWORD" mlflow
create_app_db "$AIRFLOW_DB_USER" "$AIRFLOW_DB_PASSWORD" airflow
