"""A whole monitor cycle on fakes: metrics, source separation, insufficient data,
the alert receiver."""

import json

import pandas as pd
import pytest
from fastapi.testclient import TestClient
from monitor_helpers import COLUMNS, NOW, FakeStore, record
from prometheus_client import generate_latest

from log_anomaly.monitoring import drift as drift_module
from log_anomaly.monitoring.app import create_app
from log_anomaly.monitoring.lineage import VersionInfo, version_info
from log_anomaly.monitoring.metrics import MonitorMetrics
from log_anomaly.monitoring.monitor import Monitor
from log_anomaly.monitoring.settings import MonitorSettings
from log_anomaly.monitoring.window import CaptureWindow

LABELS = pd.Series({f"a{i}": 1 for i in range(30)} | {f"n{i}": 0 for i in range(100)})


class FakeRegistry:
    def info(self, version):
        if version == "404":
            raise RuntimeError("RESOURCE_DOES_NOT_EXIST")
        return VersionInfo(version, f"run{version}", 0.5, "41124bf1f1970934946aaccf678d4ad2",
                           COLUMNS)  # fmt: skip


class FakeReferences:
    def __init__(self):
        self.calls = 0

    def get(self, md5, columns):
        self.calls += 1
        return pd.DataFrame({c: [1, 2, 3] for c in columns})


def put(store, *records):
    """As capture writes them: one object per source."""
    for source in {r["source"] for r in records}:
        body = "".join(json.dumps(r) + "\n" for r in records if r["source"] == source).encode()
        n = len(store.objects.get("capture", {}))
        store.put("capture", f"source={source}/date=2026-12-10/hour=12/{n}.jsonl", body)


def make_monitor(store, metrics, **settings):
    s = MonitorSettings(**({"drift_min_groups": 10_000, "quality_min_groups": 50,
                            "quality_min_anomalies": 5} | settings))  # fmt: skip
    refs = FakeReferences()
    m = Monitor(s, CaptureWindow(store, "capture", s.monitor_window), FakeRegistry(), refs,
                lambda: LABELS, metrics)  # fmt: skip
    return m, refs


def hdfs_traffic(version="6"):
    good = [record(f"a{i}", version=version, is_anomaly=True) for i in range(10)]
    good += [record(f"n{i}", version=version) for i in range(90)]
    return good


def scrape(metrics) -> str:
    return generate_latest(metrics.registry).decode()


def test_a_cycle_publishes_quality_per_version_and_data_quality_per_source():
    store = FakeStore()
    put(store, *hdfs_traffic("6"), *hdfs_traffic("7"),
        record("w1", source="k8s_live", unknown=3, n_lines=3))  # fmt: skip
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics)
    summary = monitor.cycle(NOW)
    text = scrape(metrics)
    assert summary["failed"] == []
    assert 'log_anomaly_monitor_live_f1{model_version="6"} 1.0' in text
    assert 'log_anomaly_monitor_live_f1_ratio{model_version="7"} 2.0' in text
    assert 'log_anomaly_monitor_benchmark_f1{model_version="6"} 0.5' in text
    assert 'log_anomaly_monitor_window_groups{source="k8s_live"} 1.0' in text
    assert 'log_anomaly_monitor_unknown_line_rate{source="k8s_live"} 1.0' in text
    assert "log_anomaly_monitor_last_success_timestamp_seconds" in text
    assert "blk_" not in text and 'id="' not in text  # no group ID in any label


def test_k8s_live_never_reaches_drift_or_quality():
    store = FakeStore()
    # k8s_live records under their own version: no drift or quality series for it
    put(
        store,
        *hdfs_traffic("6"),
        *[record(f"a{i}", source="k8s_live", version="8", is_anomaly=True) for i in range(30)],
    )
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics)
    summary = monitor.cycle(NOW)
    assert [q["model_version"] for q in summary["quality"]] == ["6"]
    assert [d["model_version"] for d in summary["drift"]] == ["6"]
    assert summary["model_records"] == 100
    text = scrape(metrics)
    for line in text.splitlines():
        if line.startswith(("log_anomaly_monitor_live", "log_anomaly_monitor_drift",
                            "log_anomaly_monitor_feature_drift")):  # fmt: skip
            assert 'model_version="8"' not in line and "k8s_live" not in line


def test_insufficient_data_is_reported_as_such():
    store = FakeStore()
    put(store, *hdfs_traffic("6")[:20])  # 20 groups: under every minimum
    metrics = MonitorMetrics()
    monitor, refs = make_monitor(store, metrics, drift_min_groups=500)
    summary = monitor.cycle(NOW)
    text = scrape(metrics)
    assert summary["drift"][0]["status"] == "insufficient data"
    assert summary["quality"][0]["status"] == "insufficient data"
    assert 'log_anomaly_monitor_drift_sufficient_data{model_version="6"} 0.0' in text
    assert "log_anomaly_monitor_drift_share" not in text  # no share at all, not 0
    assert "log_anomaly_monitor_live_f1{" not in text
    assert refs.calls == 0  # no reference downloaded for too little data


def test_drift_runs_on_the_versions_hdfs_records(monkeypatch):
    store = FakeStore()
    seen = {}

    def fake_drift(reference, current, method, threshold):
        seen["rows"] = len(current)
        return 0.4, 2, {"E1": 0.9, "unknown": 0.5, "E2": 0.01}

    monkeypatch.setattr(drift_module, "evidently_drift", fake_drift)
    put(store, *hdfs_traffic("6"), record("w1", source="k8s_live"))
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics, drift_min_groups=50)
    summary = monitor.cycle(NOW)
    assert seen["rows"] == 100  # the k8s_live group isn't in it
    assert summary["drift"][0]["top"][0] == ("E1", 0.9)
    text = scrape(metrics)
    assert 'log_anomaly_monitor_drift_share{model_version="6"} 0.4' in text
    assert 'log_anomaly_monitor_feature_drift_score{feature="E1",model_version="6"} 0.9' in text


def test_a_failing_part_is_counted_and_the_cycle_isnt_a_success():
    store = FakeStore()
    put(store, *hdfs_traffic("6"))
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics)
    monitor._labels_loader = lambda: (_ for _ in ()).throw(OSError("no labels"))
    summary = monitor.cycle(NOW)
    assert summary["failed"] == ["quality"]
    text = scrape(metrics)
    assert 'log_anomaly_monitor_cycle_errors_total{part="quality"} 1.0' in text
    assert "log_anomaly_monitor_last_success_timestamp_seconds 0.0" in text


def test_an_unknown_version_is_skipped_not_fatal():
    store = FakeStore()
    put(store, *hdfs_traffic("404"))
    monitor, _ = make_monitor(store, MonitorMetrics())
    summary = monitor.cycle(NOW)
    assert summary["failed"] == []
    assert summary["drift"][0]["status"] == "insufficient data"  # no reference without lineage


def test_version_info_from_the_mlflow_rest_responses():
    info = version_info(
        {"version": "6", "run_id": "abc"},
        {"data": {"tags": [{"key": "dvc_md5_features_train", "value": "m"},
                           {"key": "feature_columns", "value": "E1,E2,unknown,n_lines"}],
                  "metrics": [{"key": "heldout_f1", "value": 0.536}]}},
    )  # fmt: skip
    assert info == VersionInfo("6", "abc", 0.536, "m", ("E1", "E2", "unknown", "n_lines"))


def test_the_alert_receiver_logs_and_counts_each_alert(caplog):
    store = FakeStore()
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics)
    app = create_app(MonitorSettings(), monitor=monitor, metrics=metrics, run_loop=False)
    payload = {
        "version": "4", "status": "firing",
        "alerts": [
            {"status": "firing", "labels": {"alertname": "ApiDown", "severity": "critical",
                                            "job": "api"},
             "annotations": {"summary": "The API is down"}, "startsAt": "2026-12-10T12:00:00Z"},
            {"status": "resolved", "labels": {"alertname": "ApiDown", "severity": "critical"},
             "annotations": {}, "startsAt": "2026-12-10T11:00:00Z",
             "endsAt": "2026-12-10T11:05:00Z"},
        ],
    }  # fmt: skip
    with TestClient(app) as client, caplog.at_level("INFO", logger="log_anomaly.alerts"):
        assert client.post("/alerts", json=payload).json() == {"received": 2}
        recent = client.get("/alerts").json()
        text = client.get("/metrics").text
    assert [a["status"] for a in recent] == ["firing", "resolved"]
    assert recent[0]["labels"] == {"job": "api"} and recent[0]["summary"] == "The API is down"
    assert (
        'log_anomaly_monitor_alerts_received_total{alertname="ApiDown",status="firing"} 1.0' in text
    )
    assert 'alerts_received_total{alertname="ApiDown",status="resolved"} 1.0' in text
    logged = [json.loads(r.getMessage()) for r in caplog.records if r.name == "log_anomaly.alerts"]
    assert [e["alertname"] for e in logged] == ["ApiDown", "ApiDown"]


@pytest.mark.parametrize("path", ["/health/live", "/status", "/metrics"])
def test_the_endpoints_answer(path):
    store = FakeStore()
    metrics = MonitorMetrics()
    monitor, _ = make_monitor(store, metrics)
    with TestClient(create_app(monitor=monitor, metrics=metrics, run_loop=False)) as client:
        assert client.get(path).status_code == 200


def test_the_labels_come_from_the_dvc_remote_when_asked(tmp_path):
    from log_anomaly.monitoring.drift import dvc_key
    from log_anomaly.monitoring.monitor import fetch_labels

    store = FakeStore()
    md5 = "e3f954a856ae5b8dd5054ae1f4989ea1"
    store.put("dvc", dvc_key(md5), b"block_id,label\nblk_1,Anomaly\n")
    settings = MonitorSettings(
        labels_path=str(tmp_path / "labels" / "blocks.csv"), labels_dvc_md5=md5
    )
    path = fetch_labels(settings, store)
    assert path.read_bytes() == b"block_id,label\nblk_1,Anomaly\n" and store.gets == 1
    fetch_labels(settings, store)
    assert store.gets == 1  # downloaded once


def test_without_a_hash_the_labels_file_is_used_as_is(tmp_path):
    from log_anomaly.monitoring.monitor import fetch_labels

    settings = MonitorSettings(labels_path=str(tmp_path / "blocks.csv"))
    assert fetch_labels(settings, FakeStore()) == tmp_path / "blocks.csv"
