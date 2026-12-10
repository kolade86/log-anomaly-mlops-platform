"""The FastAPI inference service: one pinned model version from the MLflow registry."""

import os

# before anything imports MLflow: no assistant hint in the service's logs
os.environ.setdefault("MLFLOW_DISABLE_AGENT_HINT", "1")
