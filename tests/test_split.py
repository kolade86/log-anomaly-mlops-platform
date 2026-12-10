import csv
import json
from datetime import datetime
from pathlib import Path

import pytest

from log_anomaly.data.split import (
    SPLITS,
    assign_splits,
    block_id,
    parse_timestamp,
    split_log,
)

FIXTURES = Path(__file__).parent / "fixtures"
LOG = FIXTURES / "hdfs_sample.log"
LABELS = FIXTURES / "anomaly_label_sample.csv"

A = "blk_-1608999687919862906"  # first seen 2008-11-09 20:35:18 (appears second in the file)
B = "blk_38865049064139660"  # 20:36:15
C = "blk_7128370237687728475"  # 20:40:05; also first in the two-block line
D = "blk_3587508140051953248"  # 2008-11-10
E = "blk_-5009020203888190378"  # 2008-11-11 09:30:00, tie with F
F = "blk_1000000000000000001"  # same time as E; unlabelled


@pytest.fixture
def result(tmp_path):
    summary = split_log(LOG, LABELS, tmp_path, train=0.60, heldout=0.25)
    return tmp_path, summary


def split_lines(out_dir: Path) -> dict[str, list[bytes]]:
    return {name: (out_dir / f"{name}.log").read_bytes().splitlines() for name in SPLITS}


def test_parse_timestamp():
    assert parse_timestamp(b"081109 203615 148 INFO x") == datetime(2008, 11, 9, 20, 36, 15)
    assert parse_timestamp(b"no timestamp here") is None
    assert parse_timestamp(b"081399 203615 bad month") is None


def test_block_id_takes_first_match():
    assert block_id(b"ask x to delete  blk_7 blk_-8") == "blk_7"
    assert block_id(b"Receiving block blk_-1608999687919862906 src") == A
    assert block_id(b"no block") is None


def test_first_seen_ordering_and_tie_break(result):
    out_dir, _ = result
    with (out_dir / "blocks.csv").open(newline="") as f:
        rows = list(csv.DictReader(f))
    assert [r["block_id"] for r in rows] == [A, B, C, D, E, F]  # E < F by ID at equal times
    assert rows[0]["first_seen"] == "2008-11-09 20:35:18"


def test_split_fractions():
    first_seen = {f"blk_{i}": datetime(2008, 11, 9, 0, 0, i) for i in range(20)}
    split = assign_splits(first_seen, train=0.60, heldout=0.25)
    counts = {name: list(split.values()).count(name) for name in SPLITS}
    assert counts == {"train": 12, "heldout": 5, "ct": 3}
    # earliest blocks go to train, latest to ct
    assert split["blk_0"] == "train" and split["blk_19"] == "ct"


@pytest.mark.parametrize("train,heldout", [(0.0, 0.5), (0.6, 0.0), (0.6, 0.4), (0.9, 0.2)])
def test_split_fractions_rejected(train, heldout):
    with pytest.raises(ValueError):
        assign_splits({"blk_1": datetime(2008, 1, 1)}, train, heldout)


def test_block_integrity_and_order(result):
    out_dir, summary = result
    lines = split_lines(out_dir)
    seen: dict[str, str] = {}
    for name, rows in lines.items():
        for line in rows:
            blk = block_id(line)
            assert seen.setdefault(blk, name) == name, f"{blk} is in two splits"
    assert {b for b, s in seen.items() if s == "train"} == {A, B, C}
    assert {b for b, s in seen.items() if s == "heldout"} == {D, E}
    assert {b for b, s in seen.items() if s == "ct"} == {F}
    # A's late line (2008-11-11) stays with A in train; original order is kept
    original = [x for x in LOG.read_bytes().splitlines() if block_id(x) in {A, B, C}]
    assert lines["train"] == original


def test_dropped_and_unlabelled_counts(result):
    out_dir, summary = result
    assert summary["total"] == {"lines": 10, "blocks": 6, "anomalies": 2}
    assert summary["dropped_lines"] == {"no_block_id": 1, "no_timestamp": 0}
    assert summary["unlabelled_blocks"] == 1
    assert summary["labelled_blocks_not_in_log"] == 1
    s = summary["splits"]
    assert (s["train"]["lines"], s["heldout"]["lines"], s["ct"]["lines"]) == (6, 2, 1)
    assert (s["train"]["anomalies"], s["heldout"]["anomalies"], s["ct"]["anomalies"]) == (1, 1, 0)
    assert s["train"]["anomaly_rate"] == pytest.approx(1 / 3, abs=1e-6)
    assert s["heldout"]["first_seen_from"] == "2008-11-10 10:15:00"
    raw = (out_dir / "summary.json").read_bytes()
    assert b"\r\n" not in raw  # LF on every OS, so the DVC output hash doesn't depend on it
    assert json.loads(raw) == summary
