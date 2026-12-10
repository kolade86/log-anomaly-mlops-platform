"""The monitor's Prometheus metrics.

Each cycle's results replace the previous ones all at once (a collector that
serves the latest snapshot), so a scrape never sees half a cycle, and a result
that no longer applies (a version that left the window, a share that became
"insufficient data") disappears instead of going stale.

Labels: source, model_version, feature (a fixed set of template IDs), alertname,
status. Never a group or block ID.
"""

from __future__ import annotations

import math
import threading

from prometheus_client import CollectorRegistry, Counter, Gauge
from prometheus_client.core import GaugeMetricFamily

P = "log_anomaly_monitor_"


def _family(name: str, doc: str, labels: list[str]) -> GaugeMetricFamily:
    return GaugeMetricFamily(P + name, doc, labels=labels)


class Snapshot:
    """The metric families of one cycle."""

    def __init__(self) -> None:
        self.families: dict[str, GaugeMetricFamily] = {}

    def set(self, name: str, doc: str, value: float | None, **labels: str) -> None:
        if value is None or (isinstance(value, float) and math.isnan(value)):
            return  # unknown: no sample, rather than a misleading number
        family = self.families.get(name)
        if family is None:
            family = self.families[name] = _family(name, doc, list(labels))
        family.add_metric([str(v) for v in labels.values()], float(value))


class SnapshotCollector:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._snapshot = Snapshot()

    def publish(self, snapshot: Snapshot) -> None:
        with self._lock:
            self._snapshot = snapshot

    def collect(self):
        with self._lock:
            return list(self._snapshot.families.values())


class MonitorMetrics:
    def __init__(self) -> None:
        self.registry = r = CollectorRegistry()
        self.snapshot = SnapshotCollector()
        r.register(self.snapshot)
        self.last_success = Gauge(
            P + "last_success_timestamp_seconds",
            "When a monitor cycle last completed without errors (Unix time).",
            registry=r,
        )
        self.cycle_seconds = Gauge(
            P + "cycle_seconds", "How long the last monitor cycle took.", registry=r
        )
        self.cycle_errors = Counter(
            P + "cycle_errors",
            "Monitor cycle parts that failed, by part (window, data_quality, drift, quality).",
            ["part"],
            registry=r,
        )
        for part in ("window", "data_quality", "drift", "quality"):
            self.cycle_errors.labels(part)
        self.alerts = Counter(
            P + "alerts_received",
            "Alerts delivered by Alertmanager to the webhook, by alert name and status.",
            ["alertname", "status"],
            registry=r,
        )
