"""Prediction capture: one record per scored group, written to the object store.

Records go to the `capture` bucket as JSON Lines batches, partitioned by hour:

    s3://capture/source=<source>/date=<YYYY-MM-DD>/hour=<HH>/<time>-<host>-<id>.jsonl

Each record holds the prediction (request ID, group ID, source, model version,
score, outcome, unknown and total line counts, time) and the group's **feature
vector** (its template counts), which drift detection needs. **Never the raw
log lines.**

Capture must never slow down or break serving:

- the request only puts the scored groups into a **bounded** in-memory buffer
  (`offer`, never blocking). When the buffer is full, the groups are dropped
  and counted;
- a background thread computes the feature vectors (with the parser the served
  model loaded, so they're the model's own features) and writes a batch when it
  has `batch_size` records or `flush_seconds` have passed;
- that thread takes at most `cpu_share` of the CPU: it parses in small chunks and
  sleeps between them. In one Python process it shares the GIL with the
  requests, and parsing a whole batch at once measurably slowed them (p95 167 ms
  instead of 60 ms at 100 blocks a second). If traffic outruns that share, the
  buffer fills and capture drops and counts, rather than slowing serving;
- a failed write drops that batch and counts it. Nothing is retried for long:
  the next batch tries again.

The raw lines wait in the buffer only until their features are computed.
"""

from __future__ import annotations

import contextlib
import json
import logging
import os
import queue
import threading
import time
import uuid
from collections import defaultdict
from dataclasses import dataclass
from datetime import UTC, datetime

from log_anomaly.features.counts import feature_columns, featurize

log = logging.getLogger("log_anomaly.api")

# the fields of a capture record (besides `features`)
RECORD_FIELDS = (
    "ts", "request_id", "id", "source", "model_version",
    "score", "is_anomaly", "unknown_lines", "n_lines",
)  # fmt: skip


@dataclass(frozen=True)
class Pending:
    """One scored group, waiting for its feature vector."""

    ts: str
    request_id: str
    source: str
    model_version: str
    result: dict  # id, score, is_anomaly, unknown_lines, n_lines
    lines: list[str]  # only until the features are computed; never written


def partition_key(record: dict, host: str, batch_id: str) -> str:
    ts = datetime.fromisoformat(record["ts"])
    return (
        f"source={record['source']}/date={ts:%Y-%m-%d}/hour={ts:%H}/"
        f"{ts:%Y%m%dT%H%M%S}-{host}-{batch_id}.jsonl"
    )


def to_records(pending: list[Pending], parser, pause=None, chunk_lines: int = 500) -> list[dict]:
    """The capture records for scored groups: the prediction plus its feature vector.

    Parses about `chunk_lines` lines at a time, calling `pause(seconds_spent)`
    after each chunk (capture's CPU limit)."""
    if pause is not None and len(pending) > 1:
        records, chunk, lines = [], [], 0
        for p in pending:
            chunk.append(p)
            lines += len(p.lines)
            if lines >= chunk_lines:
                start = time.perf_counter()
                records += to_records(chunk, parser)
                pause(time.perf_counter() - start)
                chunk, lines = [], 0
        if chunk:
            records += to_records(chunk, parser)
        return records
    columns = feature_columns(parser)
    lines = [line for p in pending for line in p.lines]
    # each group's own ID for all its lines: featurize returns one row per group
    keys = [f"{i}" for i, p in enumerate(pending) for _ in p.lines]
    features = featurize(lines, parser, block_ids=keys).set_index("block_id")
    records = []
    for i, p in enumerate(pending):
        row = features.loc[str(i)] if str(i) in features.index else None
        vector = {c: (int(row[c]) if row is not None else 0) for c in columns}
        records.append(
            {
                "ts": p.ts,
                "request_id": p.request_id,
                "id": p.result["id"],
                "source": p.source,
                "model_version": p.model_version,
                "score": p.result["score"],
                "is_anomaly": p.result["is_anomaly"],
                "unknown_lines": p.result["unknown_lines"],
                "n_lines": p.result["n_lines"],
                "features": vector,
            }
        )
    return records


class S3Sink:
    """Writes one object per batch and partition to the capture bucket (boto3)."""

    def __init__(self, bucket: str, endpoint_url: str | None, timeout: float = 5.0):
        import boto3
        from botocore.config import Config

        self.bucket = bucket
        self.client = boto3.client(
            "s3",
            endpoint_url=endpoint_url,
            config=Config(
                connect_timeout=timeout,
                read_timeout=timeout,
                retries={"max_attempts": 1, "mode": "standard"},
            ),
        )

    def put(self, key: str, body: bytes) -> None:
        self.client.put_object(Bucket=self.bucket, Key=key, Body=body)


class Capture:
    """The bounded buffer and its background writer."""

    def __init__(
        self,
        sink,
        metrics,
        buffer_max: int = 20_000,
        batch_size: int = 500,
        flush_seconds: float = 10.0,
        cpu_share: float = 0.25,
        host: str | None = None,
    ):
        self.sink, self.metrics = sink, metrics
        self.batch_size, self.flush_seconds = batch_size, flush_seconds
        self.cpu_share = cpu_share
        self.host = host or os.environ.get("HOSTNAME", "api")
        self._queue: queue.Queue[Pending] = queue.Queue(maxsize=buffer_max)
        self._parser = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def set_parser(self, parser) -> None:
        """The served model's parser: set once the model is loaded."""
        self._parser = parser

    def offer(self, items: list[Pending]) -> int:
        """Buffer scored groups without ever blocking; returns how many were dropped."""
        dropped = 0
        for item in items:
            try:
                self._queue.put_nowait(item)
            except queue.Full:
                dropped += 1
        if dropped:
            self.metrics.capture_dropped.labels("buffer_full").inc(dropped)
        self.metrics.capture_buffer.set(self._queue.qsize())
        return dropped

    def start(self) -> None:
        self._thread = threading.Thread(target=self._run, name="capture", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 10.0) -> None:
        """Stop the writer, flushing what is buffered (best effort)."""
        self._stop.set()
        if self._thread:
            self._thread.join(timeout)

    def _run(self) -> None:
        batch: list[Pending] = []
        deadline = time.monotonic() + self.flush_seconds
        while not (self._stop.is_set() and self._queue.empty()):
            with contextlib.suppress(queue.Empty):
                batch.append(self._queue.get(timeout=0.2))
            now = time.monotonic()
            if batch and (len(batch) >= self.batch_size or now >= deadline or self._stop.is_set()):
                self.flush(batch)
                batch = []
            if now >= deadline:
                deadline = now + self.flush_seconds
        if batch:
            self.flush(batch)

    def flush(self, batch: list[Pending]) -> None:
        """Write a batch (one object per source and hour); on failure, drop and count it."""
        self.metrics.capture_buffer.set(self._queue.qsize())
        try:
            if self._parser is None:
                raise RuntimeError("no parser yet (the model isn't loaded)")
            records = to_records(batch, self._parser, pause=self._pause)
        except Exception as exc:  # never let capture take the API down
            self._failed(len(batch), "features", exc)
            return
        parts: dict[str, list[dict]] = defaultdict(list)
        batch_id = uuid.uuid4().hex[:12]
        for r in records:
            parts[partition_key(r, self.host, batch_id)].append(r)
        for key, rows in parts.items():
            body = "".join(json.dumps(r, separators=(",", ":")) + "\n" for r in rows)
            try:
                self.sink.put(key, body.encode())
            except Exception as exc:
                self._failed(len(rows), "write", exc)
                continue
            for source in {r["source"] for r in rows}:
                self.metrics.capture_records.labels(source).inc(
                    sum(r["source"] == source for r in rows)
                )
            self.metrics.capture_last_success.set(time.time())

    def _pause(self, busy: float) -> None:
        """Sleep so that parsing takes at most cpu_share of this thread's time."""
        if self.cpu_share < 1:
            time.sleep(busy * (1 - self.cpu_share) / self.cpu_share)

    def _failed(self, n: int, stage: str, exc: Exception) -> None:
        self.metrics.capture_errors.labels(stage).inc()
        self.metrics.capture_dropped.labels(f"{stage}_failed").inc(n)
        log.warning("capture: %s failed, %d records dropped: %s", stage, n, exc)


def pending_items(
    request_id: str, source: str, model_version: str, groups, results: list[dict]
) -> list[Pending]:
    ts = datetime.now(UTC).isoformat(timespec="milliseconds")
    return [
        Pending(ts, request_id, source, model_version, r, list(g.lines))
        for g, r in zip(groups, results, strict=True)
    ]
