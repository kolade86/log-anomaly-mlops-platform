"""Helpers for the monitor's tests. They also run in the monitor image (its own
dependencies, pandas 2), so they import nothing but the monitor and its deps."""

from datetime import UTC, datetime, timedelta

COLUMNS = ("E1", "E2", "E3", "unknown", "n_lines")
NOW = datetime(2026, 12, 10, 12, 30, tzinfo=UTC)


def record(
    id="blk_1",
    source="hdfs_replay",
    version="6",
    is_anomaly=False,
    ago=60.0,
    features=None,
    n_lines=3,
    unknown=0,
    score=0.5,
):
    ts = (NOW - timedelta(seconds=ago)).isoformat(timespec="milliseconds")
    if features is None:
        features = {"E1": 2, "E2": 1, "E3": 0, "unknown": unknown, "n_lines": n_lines}
    return {
        "ts": ts, "request_id": "r1", "id": id, "source": source, "model_version": version,
        "score": score, "is_anomaly": is_anomaly, "unknown_lines": unknown, "n_lines": n_lines,
        "features": features,
    }  # fmt: skip


class FakeStore:
    """list/get over a dict of bucket -> {key: bytes}; counts the gets."""

    def __init__(self):
        self.objects: dict[str, dict[str, bytes]] = {}
        self.gets = 0

    def put(self, bucket, key, body: bytes):
        self.objects.setdefault(bucket, {})[key] = body

    def list(self, bucket, prefix):
        return [k for k in self.objects.get(bucket, {}) if k.startswith(prefix)]

    def get(self, bucket, key):
        self.gets += 1
        return self.objects[bucket][key]
