"""Prediction capture: what it writes, and that it never slows down or breaks serving."""

# ruff: noqa: F811  (tests take the imported `registry` fixture as an argument)

import json
import threading
import time

import mlflow
import pytest
from fastapi.testclient import TestClient
from prometheus_client import generate_latest

from log_anomaly.api import app as api
from log_anomaly.api.capture import RECORD_FIELDS, Capture, Pending, partition_key
from log_anomaly.api.metrics import Metrics
from log_anomaly.api.settings import load_settings
from test_api import UNKNOWN_LINE, fixture_groups
from test_registry import do_register, registry  # noqa: F401  (the fixture)


class MemorySink:
    def __init__(self, fail=False, delay=0.0):
        self.objects, self.fail, self.delay = {}, fail, delay

    def put(self, key, body):
        time.sleep(self.delay)
        if self.fail:
            raise ConnectionError("object store unreachable")
        self.objects[key] = body


def records(sink) -> list[dict]:
    return [json.loads(line) for body in sink.objects.values() for line in body.splitlines()]


def counter(app, name, **labels) -> float:
    return app.state.metrics.registry.get_sample_value(name, labels) or 0.0


@pytest.fixture
def capturing(registry):
    """v1 served with capture into a sink of the test's choosing: make(sink) -> (http, app)."""
    client, log = registry
    assert do_register(client, log())[0] == 0
    opened = []

    def make(sink, **capture_settings):
        s = load_settings(model_version="1", load_attempts=1,
                          **({"capture_flush_seconds": 0.05} | capture_settings))  # fmt: skip
        app = api.create_app(
            s, client=mlflow.MlflowClient(), start_loading=False, capture_sink=sink
        )
        app.state.loader.run()
        assert app.state.loader.ready, app.state.loader.reason
        http = TestClient(app)
        http.__enter__()
        opened.append(http)
        return http, app

    yield make
    for http in opened:
        http.__exit__(None, None, None)


def test_capture_writes_partitioned_records_with_features_and_no_raw_lines(capturing):
    sink = MemorySink()
    http, app = capturing(sink)
    groups = fixture_groups(4)
    groups[0]["lines"].append(UNKNOWN_LINE)
    assert http.post("/detect", json={"source": "hdfs_replay", "groups": groups}).status_code == 200
    k8s = [{"id": "win-1", "lines": ["2026-12-10T12:00:00Z kube-system/coredns: SIMULATED ok"]}]
    assert http.post("/detect", json={"source": "k8s_live", "groups": k8s}).status_code == 200
    app.state.capture.stop()  # flush what's buffered

    out = records(sink)
    assert len(out) == 5
    columns = app.state.loader.model.pyfunc.unwrap_python_model().parser.ids
    for r in out:
        assert set(r) == {*RECORD_FIELDS, "features"}
        assert list(r["features"]) == [*columns, "unknown", "n_lines"]
        assert sum(r["features"].values()) == 2 * r["n_lines"]  # templates+unknown, n_lines
        assert r["features"]["unknown"] == r["unknown_lines"]
    first = next(r for r in out if r["id"] == groups[0]["id"])
    assert first["unknown_lines"] == 1 and first["model_version"] == "1"
    # never a raw line: no line of any request appears in what was written
    written = b"".join(sink.objects.values()).decode()
    for g in groups + k8s:
        for line in g["lines"]:
            assert line not in written
    assert all(k.startswith(("source=hdfs_replay/date=", "source=k8s_live/date="))
               for k in sink.objects)  # fmt: skip
    assert counter(app, "log_anomaly_capture_records_total", source="hdfs_replay") == 4
    assert counter(app, "log_anomaly_capture_records_total", source="k8s_live") == 1


def test_a_failing_object_store_drops_and_counts_and_serving_is_unaffected(capturing):
    http, app = capturing(MemorySink(fail=True))
    for _ in range(3):
        r = http.post("/detect", json={"source": "hdfs_replay", "groups": fixture_groups(2)})
        assert r.status_code == 200
    app.state.capture.stop()
    assert counter(app, "log_anomaly_capture_dropped_total", reason="write_failed") == 6
    assert counter(app, "log_anomaly_capture_errors_total", stage="write") >= 1
    assert counter(app, "log_anomaly_capture_records_total", source="hdfs_replay") == 0


def test_a_slow_object_store_doesnt_slow_requests(capturing):
    http, app = capturing(MemorySink(delay=2.0), capture_flush_seconds=0.01, capture_batch_size=1)
    start = time.perf_counter()
    for _ in range(3):
        body = {"source": "hdfs_replay", "groups": fixture_groups(2)}
        assert http.post("/detect", json=body).status_code == 200
    assert time.perf_counter() - start < 2.0  # the writer is still busy with its first put


def test_the_buffer_is_bounded_and_offer_never_blocks():
    metrics = Metrics()
    capture = Capture(MemorySink(), metrics, buffer_max=3)  # not started: nothing drains it
    items = [Pending("2026-12-10T12:00:00.000+00:00", "r", "hdfs_replay", "1",
                     {"id": f"b{i}", "score": 0.5, "is_anomaly": False, "unknown_lines": 0,
                      "n_lines": 1}, ["line"]) for i in range(5)]  # fmt: skip
    done = threading.Event()
    threading.Thread(target=lambda: (capture.offer(items), done.set())).start()
    assert done.wait(1.0)
    assert metrics.registry.get_sample_value(
        "log_anomaly_capture_dropped_total", {"reason": "buffer_full"}) == 2  # fmt: skip
    assert metrics.registry.get_sample_value("log_anomaly_capture_buffer_groups") == 3


def test_capture_off_by_setting():
    app = api.create_app(load_settings(model_version="1"), start_loading=False)
    assert app.state.capture is None
    assert b"log_anomaly_capture_enabled 0.0" in generate_latest(app.state.metrics.registry)


def test_partition_key():
    r = {"ts": "2026-12-10T07:05:09.123+00:00", "source": "k8s_live"}
    assert partition_key(r, "api-1", "abc") == (
        "source=k8s_live/date=2026-12-10/hour=07/20261210T070509-api-1-abc.jsonl"
    )


def test_features_are_parsed_in_chunks_with_pauses(capturing):
    # the chunked path gives the same records as one pass, and pauses between chunks
    from log_anomaly.api.capture import to_records

    _, app = capturing(MemorySink())
    parser = api.model_parser(app.state.loader.model)
    groups = fixture_groups(8)
    items = [Pending("2026-12-10T12:00:00.000+00:00", "r", "hdfs_replay", "1",
                     {"id": g["id"], "score": 0.5, "is_anomaly": False, "unknown_lines": 0,
                      "n_lines": len(g["lines"])}, g["lines"]) for g in groups]  # fmt: skip
    pauses = []
    chunked = to_records(items, parser, pause=pauses.append, chunk_lines=1)
    assert chunked == to_records(items, parser)
    assert len(pauses) == len(groups) and all(p >= 0 for p in pauses)  # one per chunk


def test_the_pause_keeps_capture_to_its_cpu_share(monkeypatch):
    slept = []
    monkeypatch.setattr("log_anomaly.api.capture.time.sleep", slept.append)
    Capture(MemorySink(), Metrics(), cpu_share=0.25)._pause(0.01)
    assert slept == [pytest.approx(0.03)]  # 10 ms busy, 30 ms idle: 25%
