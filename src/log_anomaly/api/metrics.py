"""Prometheus metrics, in a registry of the app's own (one per app instance).

Labels are kept low-cardinality: route templates, status codes, the model
version, the traffic source and the outcome. Never a group or block ID.
"""

from __future__ import annotations

from typing import get_args

from prometheus_client import CollectorRegistry, Counter, Gauge, Histogram

from log_anomaly.api.schemas import Source

SOURCES = get_args(Source)

# anomaly scores (the negated Isolation Forest score) lie roughly in 0.3 to 0.9
SCORE_BUCKETS = (0.3, 0.35, 0.4, 0.45, 0.5, 0.55, 0.6, 0.65, 0.7, 0.75, 0.8, 0.85, 0.9)
LATENCY_BUCKETS = (0.005, 0.01, 0.025, 0.05, 0.1, 0.15, 0.2, 0.25, 0.3, 0.5, 1.0, 2.5, 5.0, 10.0)
SLO_MAX_GROUPS = 50  # the latency SLO covers requests of at most this many groups


def size_class(groups: int) -> str:
    return "le_50" if groups <= SLO_MAX_GROUPS else "gt_50"


class Metrics:
    def __init__(self) -> None:
        self.registry = r = CollectorRegistry()
        self.requests = Counter(
            "log_anomaly_http_requests",
            "HTTP requests, by route template, method and status code.",
            ["route", "method", "status"],
            registry=r,
        )
        self.latency = Histogram(
            "log_anomaly_http_request_duration_seconds",
            "HTTP request latency, by route template and status code.",
            ["route", "status"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.detect_latency = Histogram(
            "log_anomaly_detect_duration_seconds",
            "Time to score a /detect request (200s only), by model version and request size "
            "(size: le_50 or gt_50 groups); the latency SLO is on le_50.",
            ["model_version", "size"],
            buckets=LATENCY_BUCKETS,
            registry=r,
        )
        self.predictions = Counter(
            "log_anomaly_predictions",
            "Scored groups, by model version, traffic source and outcome (anomaly or normal).",
            ["model_version", "source", "outcome"],
            registry=r,
        )
        self.lines = Counter(
            "log_anomaly_lines",
            "Log lines scored, by model version and traffic source.",
            ["model_version", "source"],
            registry=r,
        )
        self.unknown_lines = Counter(
            "log_anomaly_unknown_lines",
            "Log lines that matched no known template, by model version and traffic source.",
            ["model_version", "source"],
            registry=r,
        )
        self.scores = Histogram(
            "log_anomaly_score",
            "Anomaly scores (higher is more anomalous), by model version and traffic source.",
            ["model_version", "source"],
            buckets=SCORE_BUCKETS,
            registry=r,
        )
        self.load_seconds = Gauge(
            "log_anomaly_model_load_seconds",
            "Time to resolve, check, load and warm up the model.",
            ["model_version"],
            registry=r,
        )
        self.model_info = Gauge(
            "log_anomaly_model_info",
            "The loaded model (always 1).",
            ["name", "version", "run_id", "parser_version"],
            registry=r,
        )
        self.ready = Gauge(
            "log_anomaly_ready", "1 once the assigned model is loaded and checked.", registry=r
        )
        # prediction capture (see capture.py)
        self.capture_enabled = Gauge(
            "log_anomaly_capture_enabled", "1 if prediction capture is on.", registry=r
        )
        self.capture_records = Counter(
            "log_anomaly_capture_records",
            "Capture records written to the object store, by traffic source.",
            ["source"],
            registry=r,
        )
        self.capture_dropped = Counter(
            "log_anomaly_capture_dropped",
            "Capture records dropped (serving is unaffected), by reason: "
            "buffer_full, buffer_failed, features_failed or write_failed.",
            ["reason"],
            registry=r,
        )
        self.capture_errors = Counter(
            "log_anomaly_capture_errors",
            "Failed capture batches, by stage (features or write).",
            ["stage"],
            registry=r,
        )
        self.capture_buffer = Gauge(
            "log_anomaly_capture_buffer_groups",
            "Scored groups waiting in the capture buffer.",
            registry=r,
        )
        self.capture_last_success = Gauge(
            "log_anomaly_capture_last_success_timestamp_seconds",
            "When a capture batch was last written (Unix time).",
            registry=r,
        )
        # created at 0, so rate() and increase() work from the first failure
        for reason in ("buffer_full", "buffer_failed", "features_failed", "write_failed"):
            self.capture_dropped.labels(reason)
        for stage in ("features", "write"):
            self.capture_errors.labels(stage)
        for source in SOURCES:
            self.capture_records.labels(source)

    def model_loaded(self, model) -> None:
        self.model_info.labels(model.name, model.version, model.run_id, model.parser_version).set(1)
        self.load_seconds.labels(model.version).set(model.load_seconds)
        # Every source's counters start at 0, so a source's first traffic shows in
        # rate() and increase() (a series first scraped at its value N reads as 0).
        for source in SOURCES:
            for outcome in ("anomaly", "normal"):
                self.predictions.labels(model.version, source, outcome)
            self.lines.labels(model.version, source)
            self.unknown_lines.labels(model.version, source)
        self.ready.set(1)

    def detect_observed(self, version: str, groups: int, seconds: float) -> None:
        self.detect_latency.labels(version, size_class(groups)).observe(seconds)

    def scored(self, version: str, source: str, rows) -> None:
        for row in rows:
            outcome = "anomaly" if row["is_anomaly"] else "normal"
            self.predictions.labels(version, source, outcome).inc()
            self.lines.labels(version, source).inc(row["n_lines"])
            self.unknown_lines.labels(version, source).inc(row["unknown_lines"])
            self.scores.labels(version, source).observe(row["score"])
