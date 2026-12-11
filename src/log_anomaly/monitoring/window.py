"""The capture window: the records of the last `window` seconds, from the object store.

Capture objects are immutable and partitioned by source and hour
(`source=<s>/date=<d>/hour=<h>/...jsonl`), so each cycle lists only the hours
the window touches and downloads only objects it hasn't seen. Objects older
than the window are forgotten.

Each object is kept in a compact columnar form (`to_frame`): typed columns, the
source and version as categories, and each feature as a float32 column (prefix
`f.`, NaN where a record lacks it). Not the parsed JSON, whose dicts of 46
features per record are what made the monitor's memory grow with the window.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pandas as pd

from log_anomaly.monitoring import SOURCES

# a record's fields, as kept (request_id isn't used here; the features are expanded)
RECORD_COLUMNS = {
    "ts": "datetime64[ns, UTC]", "id": "object", "source": "category",
    "model_version": "category", "score": "float32", "is_anomaly": "bool",
    "unknown_lines": "int32", "n_lines": "int32",
}  # fmt: skip
FEATURE_PREFIX = "f."  # a feature's column: f.<name> (features include n_lines)


class S3Store:
    """list and get on an S3-compatible object store (boto3)."""

    def __init__(self, endpoint_url: str | None, timeout: float = 10.0):
        import boto3
        from botocore.config import Config

        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            config=Config(connect_timeout=timeout, read_timeout=timeout * 3),
        )

    def list(self, bucket: str, prefix: str) -> list[str]:
        keys = []
        for page in self.client.get_paginator("list_objects_v2").paginate(
            Bucket=bucket, Prefix=prefix
        ):
            keys += [o["Key"] for o in page.get("Contents", [])]
        return keys

    def get(self, bucket: str, key: str) -> bytes:
        return self.client.get_object(Bucket=bucket, Key=key)["Body"].read()


def hour_prefixes(source: str, start: datetime, end: datetime) -> list[str]:
    """The partition prefixes for every hour from start to end (UTC)."""
    hour = start.astimezone(UTC).replace(minute=0, second=0, microsecond=0)
    out = []
    while hour <= end:
        out.append(f"source={source}/date={hour:%Y-%m-%d}/hour={hour:%H}/")
        hour += timedelta(hours=1)
    return out


def parse_records(body: bytes) -> list[dict]:
    return [json.loads(line) for line in body.decode("utf-8").splitlines() if line.strip()]


def empty_frame() -> pd.DataFrame:
    return pd.DataFrame({c: pd.Series(dtype=t) for c, t in RECORD_COLUMNS.items()})


def to_frame(records: list[dict]) -> pd.DataFrame:
    """Records as compact columns; each feature a float32 column f.<name>."""
    if not records:
        return empty_frame()
    base = pd.DataFrame.from_records(records, columns=list(RECORD_COLUMNS))
    base["ts"] = pd.to_datetime(base["ts"], utc=True, format="ISO8601")
    base = base.astype({c: t for c, t in RECORD_COLUMNS.items() if c != "ts"})
    features = pd.DataFrame.from_records(
        [r.get("features") if isinstance(r.get("features"), dict) else {} for r in records]
    )
    features = features.astype("float32").add_prefix(FEATURE_PREFIX)
    return pd.concat([base, features], axis=1)


def feature_names(frame: pd.DataFrame) -> list[str]:
    return [c.removeprefix(FEATURE_PREFIX) for c in frame.columns if c.startswith(FEATURE_PREFIX)]


class CaptureWindow:
    def __init__(self, store, bucket: str, window_seconds: float, max_records: int = 500_000):
        self.store, self.bucket = store, bucket
        self.window = timedelta(seconds=window_seconds)
        self.max_records = max_records
        self._objects: dict[str, pd.DataFrame] = {}  # key -> its records (objects never change)

    def load(self, now: datetime | None = None) -> pd.DataFrame:
        """The records with ts in (now - window, now], newest last."""
        now = now or datetime.now(UTC)
        start = now - self.window
        prefixes = [p for s in SOURCES for p in hour_prefixes(s, start, now)]
        keys = {k for p in prefixes for k in self.store.list(self.bucket, p)}
        for key in keys - self._objects.keys():
            self._objects[key] = to_frame(parse_records(self.store.get(self.bucket, key)))
        for key in self._objects.keys() - keys:  # its hour has left the window
            del self._objects[key]
        if not self._objects:
            return empty_frame()
        frame = pd.concat(self._objects.values(), ignore_index=True, sort=False)
        frame = frame[(frame["ts"] > start) & (frame["ts"] <= now)]
        frame = frame.sort_values("ts", kind="stable").tail(self.max_records)
        # concat turns categories that differ between objects into plain objects
        frame = frame.astype({"source": "category", "model_version": "category"})
        return frame.reset_index(drop=True)
