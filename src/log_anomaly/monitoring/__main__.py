"""Run the monitor: `python -m log_anomaly.monitoring` (settings from the environment)."""

import os

import uvicorn

from log_anomaly.monitoring.app import create_app
from log_anomaly.monitoring.settings import MonitorSettings


def main() -> None:
    settings = MonitorSettings()
    uvicorn.run(
        create_app(settings),
        host=os.environ.get("HOST", "0.0.0.0"),  # inside the container; compose publishes 127.0.0.1
        port=settings.port,
        access_log=False,
        server_header=False,
    )


if __name__ == "__main__":
    main()
