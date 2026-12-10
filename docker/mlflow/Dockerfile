# MLflow tracking server: the official image plus the Postgres driver (backend
# store; SQLAlchemy 2.1 uses psycopg 3 for postgresql:// URLs) and boto3
# (artifacts in the S3-compatible object store).
FROM ghcr.io/mlflow/mlflow:v3.18.1

RUN pip install --no-cache-dir "psycopg[binary]==3.3.10" boto3==1.44.22
