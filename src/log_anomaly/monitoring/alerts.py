"""The Alertmanager webhook receiver: log each alert, count it, keep the latest few.

Alertmanager POSTs its webhook payload (version 4) to /alerts. Each alert in it
becomes one JSON log line (`"event": "alert"`) and increments
`log_anomaly_monitor_alerts_received_total{alertname, status}`. This proves
delivery end to end without email or chat credentials.
"""

from __future__ import annotations

import json
import logging
import threading
from collections import deque
from datetime import UTC, datetime

log = logging.getLogger("log_anomaly.alerts")


class AlertReceiver:
    def __init__(self, counter, keep: int = 200):
        self.counter = counter
        self._recent: deque[dict] = deque(maxlen=keep)
        self._lock = threading.Lock()

    def receive(self, payload: dict) -> int:
        alerts = payload.get("alerts") or []
        for alert in alerts:
            labels = alert.get("labels") or {}
            entry = {
                "event": "alert",
                "received_at": datetime.now(UTC).isoformat(timespec="seconds"),
                "alertname": labels.get("alertname", "unknown"),
                "status": alert.get("status", payload.get("status", "unknown")),
                "severity": labels.get("severity"),
                "labels": {k: v for k, v in labels.items() if k not in ("alertname", "severity")},
                "summary": (alert.get("annotations") or {}).get("summary"),
                "starts_at": alert.get("startsAt"),
                "ends_at": alert.get("endsAt"),
            }
            self.counter.labels(entry["alertname"], entry["status"]).inc()
            with self._lock:
                self._recent.append(entry)
            log.info(json.dumps(entry))
        return len(alerts)

    def recent(self) -> list[dict]:
        with self._lock:
            return list(self._recent)
