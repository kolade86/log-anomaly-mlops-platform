"""The inference API: one assigned model version, its health, metrics and info.

Endpoints:
  POST /detect        score groups of raw log lines (503 until the model is ready)
  GET  /health/live   the process is up
  GET  /health/ready  200 only once the assigned version is loaded and checked
  GET  /info          the app version and the loaded model
  GET  /metrics       Prometheus metrics

Run it with `python -m log_anomaly.api` (see __main__.py).
"""

from __future__ import annotations

import json
import logging
import sys
import time
import uuid
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from importlib.metadata import version as package_version

import pandas as pd
from fastapi import FastAPI, HTTPException, Request, Response
from fastapi.responses import JSONResponse
from prometheus_client import CONTENT_TYPE_LATEST, generate_latest

from log_anomaly.api.capture import Capture, S3Sink, pending_items
from log_anomaly.api.metrics import Metrics
from log_anomaly.api.model_loader import ModelLoader
from log_anomaly.api.schemas import DetectRequest, DetectResponse, GroupResult
from log_anomaly.api.settings import Settings, load_settings

APP_NAME = "log-anomaly-api"
VERSION_HEADER = "X-Model-Version"
log = logging.getLogger("log_anomaly.api")
predictions_log = logging.getLogger("log_anomaly.predictions")


def configure_logging() -> None:
    """App logs as text; the prediction log as one JSON object per line (stdout)."""
    if not predictions_log.handlers:
        handler = logging.StreamHandler(sys.stdout)
        handler.setFormatter(logging.Formatter("%(message)s"))
        predictions_log.addHandler(handler)
        predictions_log.setLevel(logging.INFO)
        predictions_log.propagate = False
    if not log.handlers:
        handler = logging.StreamHandler(sys.stderr)
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        log.addHandler(handler)
        log.setLevel(logging.INFO)


class BodySizeLimit:
    """Reject request bodies over `max_bytes` with 413, before any parsing."""

    def __init__(self, app, max_bytes: int):
        self.app, self.max_bytes = app, max_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in ("POST", "PUT", "PATCH"):
            return await self.app(scope, receive, send)
        declared = dict(scope["headers"]).get(b"content-length")
        if declared is not None and (not declared.isdigit() or int(declared) > self.max_bytes):
            return await self._too_large(scope, receive, send)
        body, more = b"", True
        while more:
            message = await receive()
            if message["type"] == "http.disconnect":
                return
            body += message.get("body", b"")
            more = message.get("more_body", False)
            if len(body) > self.max_bytes:
                return await self._too_large(scope, receive, send)
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay, send)

    async def _too_large(self, scope, receive, send):
        detail = f"request body larger than {self.max_bytes} bytes"
        await JSONResponse({"detail": detail}, status_code=413)(scope, receive, send)


class RequestMetrics:
    """Count and time every request by route template (never the raw path) and status."""

    def __init__(self, app, metrics: Metrics):
        self.app, self.metrics = app, metrics

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            return await self.app(scope, receive, send)
        start, status = time.perf_counter(), 500

        async def send_and_record(message):
            nonlocal status
            if message["type"] == "http.response.start":
                status = message["status"]
            await send(message)

        try:
            await self.app(scope, receive, send_and_record)
        finally:
            route = getattr(scope.get("route"), "path", None) or "unmatched"
            self.metrics.requests.labels(route, scope["method"], str(status)).inc()
            self.metrics.latency.labels(route, str(status)).observe(time.perf_counter() - start)


def _check_limits(req: DetectRequest, settings: Settings) -> None:
    if len(req.groups) > settings.max_groups:
        raise HTTPException(413, f"{len(req.groups)} groups; at most {settings.max_groups}")
    n_lines = sum(len(g.lines) for g in req.groups)
    if n_lines > settings.max_lines:
        raise HTTPException(413, f"{n_lines} lines; at most {settings.max_lines} per request")
    seen = set()
    for g in req.groups:
        if len(g.id) > settings.max_group_id_length:
            raise HTTPException(
                422, f"a group id is longer than {settings.max_group_id_length} characters"
            )
        if g.id in seen:
            raise HTTPException(422, f"group id {g.id!r} appears more than once")
        seen.add(g.id)
        if any(len(line) > settings.max_line_length for line in g.lines):
            raise HTTPException(
                422,
                f"group {g.id!r} has a line longer than {settings.max_line_length} characters",
            )


def model_parser(model):
    """The parser the served model loaded (its own templates), for capture's features."""
    return model.pyfunc.unwrap_python_model().parser


def create_app(
    settings: Settings | None = None, client=None, start_loading: bool = True, capture_sink=None
):
    """The app. `client` (an MlflowClient), `start_loading` and `capture_sink` (where
    capture writes, instead of the object store; it turns capture on) are for tests."""
    settings = settings or load_settings()
    configure_logging()
    metrics = Metrics()
    capture = None
    if settings.capture_enabled or capture_sink is not None:
        capture = Capture(
            capture_sink or S3Sink(settings.capture_bucket, settings.capture_endpoint_url),
            metrics,
            buffer_max=settings.capture_buffer_max,
            batch_size=settings.capture_batch_size,
            flush_seconds=settings.capture_flush_seconds,
            cpu_share=settings.capture_cpu_share,
        )
    metrics.capture_enabled.set(1 if capture else 0)

    def on_ready(model) -> None:
        metrics.model_loaded(model)
        if capture:
            capture.set_parser(model_parser(model))

    loader = ModelLoader(settings, client=client, on_ready=on_ready)
    app_version = package_version("log-anomaly")

    @asynccontextmanager
    async def lifespan(_app):
        log.info(
            "%s %s (git %s) starting: serving %s v%s",
            APP_NAME, app_version, settings.git_sha, settings.model_name, settings.model_version,
        )  # fmt: skip
        if capture:
            capture.start()
        if start_loading:
            loader.start()
        yield
        loader.stop()  # ends any retry wait
        if capture:
            capture.stop()

    app = FastAPI(
        title="Log anomaly detection API",
        version=app_version,
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
    )
    app.state.settings, app.state.loader, app.state.metrics = settings, loader, metrics
    app.state.capture = capture
    app.add_middleware(BodySizeLimit, max_bytes=settings.max_body_bytes)
    app.add_middleware(RequestMetrics, metrics=metrics)  # outermost: counts the 413s too

    @app.get("/health/live")
    def live() -> dict:
        return {"status": "alive"}

    @app.get("/health/ready")
    def ready() -> JSONResponse:
        body = {
            "status": loader.status,
            "reason": loader.reason,
            "model_name": settings.model_name,
            "model_version": settings.model_version,
        }
        return JSONResponse(body, status_code=200 if loader.ready else 503)

    @app.get("/info")
    def info() -> dict:
        model = loader.model.info() if loader.model else None
        return {
            "app": {"name": APP_NAME, "version": app_version, "git_sha": settings.git_sha},
            "model": {
                "assigned": {"name": settings.model_name, "version": settings.model_version},
                "status": loader.status,
                "reason": loader.reason,
                "loaded": model,
            },
        }

    @app.get("/metrics")
    def prometheus_metrics() -> Response:
        return Response(generate_latest(metrics.registry), media_type=CONTENT_TYPE_LATEST)

    @app.post("/detect", response_model=DetectResponse)
    def detect(req: DetectRequest, response: Response, request: Request) -> DetectResponse:
        # a sync endpoint: FastAPI runs it in its thread pool, off the event loop
        started = time.perf_counter()
        model = loader.model
        if not loader.ready or model is None:
            raise HTTPException(503, f"model not ready: {loader.reason}")
        _check_limits(req, settings)
        request_id = uuid.uuid4().hex
        frame = pd.DataFrame(
            {
                "line": [line for g in req.groups for line in g.lines],
                "block_id": [g.id for g in req.groups for _ in g.lines],
            }
        )
        out = model.pyfunc.predict(frame)
        rows = {row["block_id"]: row for row in out.to_dict("records")}
        missing = [g.id for g in req.groups if g.id not in rows]
        if missing:
            raise HTTPException(500, f"the model returned no score for {len(missing)} groups")
        results = [
            GroupResult(
                id=g.id,
                score=float(rows[g.id]["score"]),
                is_anomaly=bool(rows[g.id]["is_anomaly"]),
                unknown_lines=int(rows[g.id]["unknown_lines"]),
                n_lines=int(rows[g.id]["n_lines"]),
            )
            for g in req.groups
        ]
        rows_out = [r.model_dump() for r in results]
        metrics.scored(model.version, req.source, rows_out)
        if capture:
            try:  # capture never fails a request: it only buffers, and counts what it drops
                capture.offer(
                    pending_items(request_id, req.source, model.version, req.groups, rows_out)
                )
            except Exception:
                log.exception("capture: buffering failed")
                metrics.capture_dropped.labels("buffer_failed").inc(len(rows_out))
        ts = datetime.now(UTC).isoformat(timespec="milliseconds")
        for r in results:  # never the raw lines
            predictions_log.info(
                json.dumps(
                    {
                        "ts": ts,
                        "event": "prediction",
                        "request_id": request_id,
                        "id": r.id,
                        "score": r.score,
                        "is_anomaly": r.is_anomaly,
                        "unknown_lines": r.unknown_lines,
                        "model_version": model.version,
                        "source": req.source,
                    }
                )
            )
        metrics.detect_observed(model.version, len(req.groups), time.perf_counter() - started)
        response.headers[VERSION_HEADER] = model.version
        response.headers["X-Request-ID"] = request_id
        return DetectResponse(
            model_name=model.name,
            model_version=model.version,
            request_id=request_id,
            groups=results,
        )

    return app
