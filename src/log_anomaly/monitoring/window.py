"""The capture window: the records of the last `window` seconds, from the object store.

Capture objects are immutable and partitioned by source and hour
(`source=<s>/date=<d>/hour=<h>/...jsonl`), so each cycle lists only the hours
the window touches and downloads only objects it hasn't seen. Objects older
than the window are forgotten.
"""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta

import pandas as pd

from log_anomaly.monitoring import SOURCES

RECORD_COLUMNS = [
    "ts", "request_id", "id", "source", "model_version",
    "score", "is_anomaly", "unknown_lines", "n_lines", "features",
]  # fmt: skip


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


class CaptureWindow:
    def __init__(self, store, bucket: str, window_seconds: float, max_records: int = 500_000):
        self.store, self.bucket = store, bucket
        self.window = timedelta(seconds=window_seconds)
        self.max_records = max_records
        self._objects: dict[str, list[dict]] = {}  # key -> its records (objects never change)

    def load(self, now: datetime | None = None) -> pd.DataFrame:
        """The records with ts in (now - window, now], newest last."""
        now = now or datetime.now(UTC)
        start = now - self.window
        prefixes = [p for s in SOURCES for p in hour_prefixes(s, start, now)]
        keys = {k for p in prefixes for k in self.store.list(self.bucket, p)}
        for key in keys - self._objects.keys():
            self._objects[key] = parse_records(self.store.get(self.bucket, key))
        for key in self._objects.keys() - keys:  # its hour has left the window
            del self._objects[key]
        rows = [r for records in self._objects.values() for r in records]
        frame = pd.DataFrame(rows, columns=RECORD_COLUMNS)
        if frame.empty:
            return frame
        ts = pd.to_datetime(frame["ts"], utc=True, format="ISO8601")
        frame = frame[(ts > start) & (ts <= now)].assign(_ts=ts)
        frame = frame.sort_values("_ts").drop(columns="_ts").tail(self.max_records)
        return frame.reset_index(drop=True)
