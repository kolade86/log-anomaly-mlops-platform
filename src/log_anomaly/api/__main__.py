"""Run the API: `python -m log_anomaly.api` (HOST and PORT from the environment).

Exits with a clear message, before serving anything, if the settings are
missing or invalid (MODEL_VERSION above all).
"""

import os
import sys

import uvicorn

from log_anomaly.api.app import create_app
from log_anomaly.api.settings import SettingsError, load_settings


def main() -> None:
    try:
        settings = load_settings()
    except SettingsError as exc:
        print(f"log-anomaly-api: {exc}", file=sys.stderr)
        sys.exit(2)
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("HOST", "0.0.0.0"),  # inside the container; compose publishes 127.0.0.1
        port=int(os.environ.get("PORT", "8000")),
        access_log=False,  # requests are counted in /metrics; predictions have their own log
        server_header=False,
    )


if __name__ == "__main__":
    main()
