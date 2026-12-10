#!/usr/bin/env bash
# Runs once, when the Postgres volume is first created: a login role and a
# database just for MLflow, separate from the admin user.
set -euo pipefail

psql -v ON_ERROR_STOP=1 --username "$POSTGRES_USER" --dbname postgres \
  -v role="$MLFLOW_DB_USER" -v pw="$MLFLOW_DB_PASSWORD" <<'SQL'
CREATE ROLE :"role" LOGIN PASSWORD :'pw';
CREATE DATABASE mlflow OWNER :"role";
REVOKE ALL ON DATABASE mlflow FROM PUBLIC;
SQL
