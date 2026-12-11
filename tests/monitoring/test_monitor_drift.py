"""Drift with Evidently. Evidently needs pandas 2, so these run in the monitor image
(CI: docker build --target test) and are skipped where it isn't installed."""

import io

import numpy as np
import pandas as pd
import pytest
from monitor_helpers import COLUMNS, FakeStore, record

from log_anomaly.monitoring.drift import References, current_features, drift, dvc_key
from log_anomaly.monitoring.window import to_frame

evidently = pytest.importorskip("evidently")


def features(n: int, seed: int, shift: int = 0) -> pd.DataFrame:
    rng = np.random.default_rng(seed)
    df = pd.DataFrame({c: rng.poisson(3, n) for c in COLUMNS})
    if shift:
        df["E1"] = df["E1"] + shift
        df["unknown"] = df["unknown"] + shift
    return df


def as_records(df: pd.DataFrame) -> pd.DataFrame:
    return to_frame([record(f"b{i}", features=f) for i, f in enumerate(df.to_dict("records"))])


def test_no_drift_gives_a_low_share_and_a_shift_a_high_one():
    reference = features(3000, seed=0)
    same = drift("6", as_records(features(1000, seed=1)), reference, COLUMNS, min_groups=500)
    shifted = drift("6", as_records(features(1000, 1, shift=6)), reference, COLUMNS, 500)
    assert same.sufficient and same.share <= 0.2 and same.drifted <= 1
    assert shifted.sufficient and shifted.drifted >= 2 and shifted.share >= 0.4
    top = [name for name, _ in shifted.top(2)]
    assert set(top) == {"E1", "unknown"}  # the shifted features rank first
    assert set(shifted.scores) == set(COLUMNS)


def test_below_the_minimum_it_is_insufficient_data_not_zero():
    result = drift("6", as_records(features(100, 1)), features(3000, 0), COLUMNS, min_groups=500)
    assert result.sufficient is False and result.share is None and result.groups == 100


def test_current_features_fill_a_missing_column_with_zero():
    records = to_frame([record("b1", features={"E1": 2}), record("b2", features={"E2": 1, "x": 9})])
    df = current_features(records, ("E1", "E2"))
    assert df.to_dict("records") == [{"E1": 2, "E2": 0}, {"E1": 0, "E2": 1}]


def test_the_reference_comes_from_the_dvc_remote_once(tmp_path):
    store = FakeStore()
    md5 = "41124bf1f1970934946aaccf678d4ad2"
    buf = io.BytesIO()
    features(50, 0).assign(block_id="b", label=0).to_parquet(buf)
    store.put("dvc", dvc_key(md5), buf.getvalue())
    assert dvc_key(md5) == "files/md5/41/124bf1f1970934946aaccf678d4ad2"
    refs = References(store, "dvc", "", tmp_path, rows=20, seed=0)
    sample = refs.get(md5, COLUMNS)
    assert list(sample.columns) == list(COLUMNS) and len(sample) == 20
    refs2 = References(store, "dvc", "", tmp_path, rows=20, seed=0)  # a new process
    assert refs2.get(md5, COLUMNS).equals(sample)  # the same sample, from the disk cache
    assert store.gets == 1


def test_the_reference_sample_is_real_rows_of_the_file(tmp_path):
    store = FakeStore()
    md5 = "0123456789abcdef0123456789abcdef"
    full = features(50, 0).assign(block_id=[f"b{i}" for i in range(50)], label=0)
    buf = io.BytesIO()
    full.to_parquet(buf)
    store.put("dvc", dvc_key(md5), buf.getvalue())
    sample = References(store, "dvc", "", tmp_path, rows=20, seed=1).get(md5, COLUMNS)
    rows = {tuple(r) for r in full[list(COLUMNS)].itertuples(index=False)}
    assert all(tuple(r) in rows for r in sample.itertuples(index=False))
    assert len(sample) == 20
    small = References(store, "dvc", "", tmp_path / "b", rows=500, seed=1).get(md5, COLUMNS)
    assert len(small) == 50  # fewer rows than asked for: all of them
