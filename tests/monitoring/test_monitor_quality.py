import math

import pandas as pd
import pytest
from monitor_helpers import COLUMNS, record

from log_anomaly.monitoring.quality import data_quality, live_quality, model_records
from log_anomaly.monitoring.window import to_frame


def frame(*records):
    return to_frame(list(records))


def test_data_quality_per_source():
    records = frame(
        record("b1", n_lines=10, unknown=1),
        record("b2", n_lines=0, unknown=0),
        record("b3", n_lines=20_000, unknown=0),
        record("b4", features={"E1": 1}),  # lacks the other expected columns
        record("w1", source="k8s_live", n_lines=5, unknown=5, version="6"),
    )
    dq = {d.source: d for d in data_quality(records, {"6": COLUMNS}, oversized_lines=10_000)}
    hdfs, k8s = dq["hdfs_replay"], dq["k8s_live"]
    assert (hdfs.groups, hdfs.lines, hdfs.unknown_lines) == (4, 20_013, 1)
    assert (hdfs.empty_groups, hdfs.oversized_groups, hdfs.missing_features_groups) == (1, 1, 1)
    assert k8s.groups == 1 and k8s.unknown_rate == 1.0


def test_a_version_without_known_columns_isnt_checked_for_missing_ones():
    dq = data_quality(frame(record(features={})), {}, oversized_lines=10)
    assert dq[0].missing_features_groups == 0


LABELS = pd.Series({"a1": 1, "a2": 1, "n1": 0, "n2": 0, "n3": 0})


def test_live_quality_per_version_with_the_benchmark_ratio():
    records = frame(
        record("a1", is_anomaly=True), record("a2", is_anomaly=False),
        record("n1", is_anomaly=True), record("n2"), record("n3"),
        record("unlabelled"),
        record("a1", version="7", is_anomaly=True), record("n1", version="7"),
    )  # fmt: skip
    out = {
        q.model_version: q
        for q in live_quality(records, LABELS, {"6": 0.5, "7": 0.8}, min_groups=2, min_anomalies=1)
    }
    v6, v7 = out["6"], out["7"]
    assert (v6.tp, v6.fp, v6.fn, v6.tn, v6.unlabelled) == (1, 1, 1, 2, 1)
    assert v6.precision == 0.5 and v6.recall == 0.5 and v6.f1 == 0.5
    assert v6.fpr == pytest.approx(1 / 3)
    assert v6.f1_ratio == pytest.approx(1.0)  # 0.5 / benchmark 0.5
    assert v7.f1 == 1.0 and v7.f1_ratio == pytest.approx(1.25)


def test_k8s_live_never_reaches_quality():
    # the same labelled IDs, sent as k8s_live, must not change a thing
    hdfs = [record("a1", is_anomaly=True), record("n1")]
    k8s = [record("a1", source="k8s_live"), record("n1", source="k8s_live", is_anomaly=True),
           record("a2", source="k8s_live", version="99")]  # fmt: skip
    alone = live_quality(frame(*hdfs), LABELS, {}, 1, 1)
    mixed = live_quality(frame(*hdfs, *k8s), LABELS, {}, 1, 1)
    assert mixed == alone
    assert {q.model_version for q in mixed} == {"6"}  # no version 99
    assert set(model_records(frame(*hdfs, *k8s))["source"]) == {"hdfs_replay"}


def test_too_few_samples_are_insufficient_not_zero():
    q = live_quality(frame(record("a1", is_anomaly=True), record("n1")), LABELS,
                     {"6": 0.5}, min_groups=1000, min_anomalies=20)[0]  # fmt: skip
    assert q.sufficient is False and q.groups == 2
    few_anomalies = live_quality(frame(*[record("n1")] * 5, record("a1")), LABELS, {},
                                 min_groups=5, min_anomalies=2)[0]  # fmt: skip
    assert few_anomalies.sufficient is False  # enough groups, too few anomalies


def test_no_benchmark_gives_no_ratio():
    q = live_quality(frame(record("a1", is_anomaly=True)), LABELS, {}, 1, 1)[0]
    assert q.f1_ratio is None and q.f1 == 1.0
    assert math.isnan(q.fpr)  # no negatives
