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


# incident simulations


def test_only_anomalies_keeps_just_the_chosen_blocks(tmp_path):
    path = tmp_path / "heldout.log"
    path.write_text("\n".join(LOG) + "\n")
    blocks = replay.read_blocks(path, 5, keep={"blk_3"}.__contains__)
    assert list(blocks) == ["blk_3"] and len(blocks["blk_3"]) == 2


def test_corrupt_turns_a_share_of_lines_into_unknown_forms(fitted_parser):
    from log_anomaly.features.counts import featurize

    blocks = {f"blk_{i}": [line.replace("blk_1", f"blk_{i}") for line in (LOG[0], LOG[4])] * 50
              for i in range(10)}  # fmt: skip
    original = {b: list(lines) for b, lines in blocks.items()}
    changed = replay.corrupt(blocks, 0.3, seed=1)
    total = sum(map(len, blocks.values()))
    assert 0.25 < changed / total < 0.35
    for b, lines in blocks.items():
        assert len(lines) == len(original[b])  # same lines per block, still that block's
        for new, old in zip(lines, original[b], strict=True):
            if new != old:
                assert "SIMULATED-" in new and new.endswith(b)
                assert new.split(": ", 1)[0] == old.split(": ", 1)[0]  # header kept
    lines = [line for lines in blocks.values() for line in lines]
    features = featurize(lines, fitted_parser.parser)
    assert features["unknown"].sum() >= changed  # the parser knows none of them
    assert replay.corrupt({k: list(v) for k, v in original.items()}, 0.3, seed=1) == changed


def test_synthetic_k8s_lines_come_in_time_window_groups():
    start = replay.datetime(2026, 12, 10, 12, 0, tzinfo=replay.UTC)
    groups = replay.synthetic_k8s(50, per_window=20, seed=0, start=start)
    assert list(groups) == ["k8s-window-20261210T1200", "k8s-window-20261210T1201",
                            "k8s-window-20261210T1202"]  # fmt: skip
    assert [len(v) for v in groups.values()] == [20, 20, 10]
    assert all(" SIMULATED " in line for v in groups.values() for line in v)


def test_the_port_option_targets_another_api():
    assert replay.with_port("http://127.0.0.1:8000", 8001) == "http://127.0.0.1:8001"
    assert replay.with_port("http://127.0.0.1:8000", None) == "http://127.0.0.1:8000"


def test_synthetic_needs_k8s_live():
    import pytest

    with pytest.raises(SystemExit):
        replay.main(["--synthetic", "10"])
