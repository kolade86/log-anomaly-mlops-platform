"""The monitor service: the cycle loop in a thread, plus a small HTTP API.

Endpoints:
  GET  /health/live   the process is up
  GET  /metrics       Prometheus metrics (data quality, drift, live quality, alerts)
  GET  /status        the last cycle's summary (JSON)
  POST /alerts        the Alertmanager webhook receiver
  GET  /alerts        the latest alerts received
"""

from __future__ import annotations

import logging
import sys
import threading
from contextlib import asynccontextmanager

from fastapi import FastAPI, Request, Response
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from log_anomaly.monitoring.alerts import AlertReceiver
from log_anomaly.monitoring.metrics import MonitorMetrics
from log_anomaly.monitoring.monitor import Monitor
from log_anomaly.monitoring.settings import MonitorSettings


def configure_logging() -> None:
    root = logging.getLogger("log_anomaly")
    if not root.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        root.addHandler(handler)
        root.setLevel(logging.INFO)


def create_app(
    settings: MonitorSettings | None = None,
    monitor: Monitor | None = None,
    metrics: MonitorMetrics | None = None,
    run_loop: bool = True,
) -> FastAPI:
    """The app. `monitor`, `metrics` and `run_loop` are for tests."""
    configure_logging()
    settings = settings or MonitorSettings()
    metrics = metrics or MonitorMetrics()
    monitor = monitor or Monitor.from_settings(settings, metrics)
    receiver = AlertReceiver(metrics.alerts)

    @asynccontextmanager
    async def lifespan(_app):
        thread = None
        if run_loop:
            thread = threading.Thread(target=monitor.run_forever, name="monitor", daemon=True)
            thread.start()
        yield
        monitor.stop()

    app = FastAPI(title="Log anomaly monitor", lifespan=lifespan, docs_url=None, redoc_url=None)
    app.state.monitor, app.state.receiver = monitor, receiver

    @app.get("/health/live")
    def live() -> dict:
        return {"status": "alive"}

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.get("/status")
    def status() -> dict:
        return monitor.last

    @app.post("/alerts")
    async def alerts(request: Request) -> dict:
        return {"received": receiver.receive(await request.json())}

    @app.get("/alerts")
    def recent_alerts() -> list[dict]:
        return receiver.recent()

    return app
