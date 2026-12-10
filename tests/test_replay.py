"""The replay client's pure parts: reading blocks, batching, percentiles, live quality."""

import importlib.util

from conftest import ROOT

spec = importlib.util.spec_from_file_location("replay", ROOT / "scripts" / "replay.py")
replay = importlib.util.module_from_spec(spec)
spec.loader.exec_module(replay)

LOG = [
    "081109 203518 143 INFO dfs.DataNode: Receiving block blk_1 src: /10.0.0.1:1",
    "081109 203518 143 INFO dfs.DataNode: Receiving block blk_2 src: /10.0.0.1:1",
    "081109 203519 143 INFO dfs.FSNamesystem: no block here",
    "081109 203519 145 INFO dfs.DataNode: Receiving block blk_3 src: /10.0.0.1:1",
    "081109 203520 145 INFO dfs.DataNode: PacketResponder 1 for block blk_1 terminating",
    "081109 203521 145 INFO dfs.DataNode: PacketResponder 1 for block blk_3 terminating",
]


def test_read_blocks_keeps_all_lines_of_the_first_blocks(tmp_path):
    path = tmp_path / "heldout.log"
    path.write_bytes(("\r\n".join(LOG) + "\r\n").encode())
    blocks = replay.read_blocks(path, 2)
    assert list(blocks) == ["blk_1", "blk_2"]
    assert blocks["blk_1"] == [LOG[0], LOG[4]]  # later lines too; line endings removed
    assert list(replay.read_blocks(path, 5, skip=1)) == ["blk_2", "blk_3"]


def test_batches_respect_both_limits():
    blocks = {f"b{i}": ["x"] * n for i, n in enumerate([3, 3, 3, 9, 1])}
    sizes = [[len(g["lines"]) for g in b] for b in replay.batches(blocks, size=2, max_lines=10)]
    assert sizes == [[3, 3], [3], [9, 1]]


def test_percentile_is_nearest_rank():
    values = list(range(1, 101))
    assert replay.percentile(values, 50) == 50 and replay.percentile(values, 99) == 99
    assert replay.percentile([7.0], 95) == 7.0


def test_quality_against_labels():
    results = [
        {"block_id": "a", "is_anomaly": True},
        {"block_id": "b", "is_anomaly": True},
        {"block_id": "c", "is_anomaly": False},
        {"block_id": "d", "is_anomaly": False},
        {"block_id": "unlabelled", "is_anomaly": True},
    ]
    q = replay.quality(results, {"a": 1, "b": 0, "c": 1, "d": 0})
    assert (q["tp"], q["fp"], q["fn"], q["tn"]) == (1, 1, 1, 1)
    assert q["precision"] == q["recall"] == q["f1"] == q["fpr"] == 0.5
    assert q["labelled_blocks"] == 4
