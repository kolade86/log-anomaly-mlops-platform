import json
from datetime import timedelta

from monitor_helpers import NOW, FakeStore, record

from log_anomaly.monitoring.window import CaptureWindow, feature_names, hour_prefixes, to_frame


def jsonl(*records) -> bytes:
    return "".join(json.dumps(r) + "\n" for r in records).encode()


def test_hour_prefixes_cover_the_window():
    assert hour_prefixes("k8s_live", NOW - timedelta(minutes=45), NOW) == [
        "source=k8s_live/date=2026-12-10/hour=11/",
        "source=k8s_live/date=2026-12-10/hour=12/",
    ]


def test_the_window_keeps_only_its_records_and_reads_each_object_once():
    store = FakeStore()
    store.put("capture", "source=hdfs_replay/date=2026-12-10/hour=12/a.jsonl",
              jsonl(record("blk_new", ago=60), record("blk_old", ago=20 * 60)))  # fmt: skip
    store.put("capture", "source=k8s_live/date=2026-12-10/hour=12/b.jsonl",
              jsonl(record("w1", source="k8s_live", ago=30)))  # fmt: skip
    store.put("capture", "source=hdfs_replay/date=2026-12-10/hour=09/c.jsonl",
              jsonl(record("blk_ancient", ago=3 * 3600)))  # fmt: skip
    window = CaptureWindow(store, "capture", window_seconds=15 * 60)

    frame = window.load(NOW)
    assert sorted(frame["id"]) == ["blk_new", "w1"]  # 20 min and 3 h ago: outside
    assert store.gets == 2  # the 09:00 partition isn't even listed
    window.load(NOW + timedelta(seconds=30))
    assert store.gets == 2  # objects never change: cached


def test_an_empty_window_is_an_empty_frame():
    store = FakeStore()
    frame = CaptureWindow(store, "capture", 900).load(NOW)
    assert frame.empty and {"id", "source", "model_version", "is_anomaly"} <= set(frame.columns)


def test_the_newest_records_are_kept_when_there_are_too_many():
    store = FakeStore()
    store.put("capture", "source=hdfs_replay/date=2026-12-10/hour=12/a.jsonl",
              jsonl(*[record(f"blk_{i}", ago=100 - i) for i in range(10)]))  # fmt: skip
    frame = CaptureWindow(store, "capture", 900, max_records=3).load(NOW)
    assert list(frame["id"]) == ["blk_7", "blk_8", "blk_9"]


def test_records_are_kept_as_compact_columns_not_dicts():
    frame = to_frame(
        [record("b1", features={"E1": 2, "n_lines": 3}), record("b2", features={"E2": 1})]
    )
    assert "features" not in frame.columns and "request_id" not in frame.columns
    assert sorted(feature_names(frame)) == ["E1", "E2", "n_lines"]
    assert all(frame[f"f.{c}"].dtype == "float32" for c in feature_names(frame))
    assert str(frame["source"].dtype) == "category" and str(frame["ts"].dtype).startswith(
        "datetime64"
    )
    assert frame["f.E2"].isna().tolist() == [True, False]  # b1 lacks E2: NaN, not 0
    assert frame["n_lines"].tolist() == [3, 3]  # the record's own field, not the feature
