from collections import Counter
from pathlib import Path

import pandas as pd
import pytest

from log_anomaly.data.split import split_log
from log_anomaly.features.counts import attach_labels, featurize, to_x
from log_anomaly.parsing.lines import block_id
from log_anomaly.parsing.templates import fit, load_params

FIXTURES = Path(__file__).parent / "fixtures"
LOG = FIXTURES / "hdfs_sample.log"
LABELS = FIXTURES / "anomaly_label_sample.csv"
PARAMS = load_params(Path(__file__).parent.parent / "params.yaml")
LINES = LOG.read_bytes().splitlines(keepends=True)


@pytest.fixture(scope="module")
def parser():
    return fit(LINES, PARAMS).parser


def test_fixed_column_order(parser):
    df = featurize(LINES, parser)
    ids = [f"E{i}" for i in range(1, len(parser.ids) + 1)]
    assert list(df.columns) == ["block_id", *ids, "unknown", "n_lines"]
    assert list(to_x(df).columns) == [*ids, "unknown", "n_lines"]


def test_batch_equals_online(parser):
    """Featurizing the file equals featurizing each block's lines on their own."""
    batch = featurize(LINES, parser)
    per_block: dict[str, list[bytes]] = {}
    for line in LINES:
        blk = block_id(line.decode())
        if blk:
            per_block.setdefault(blk, []).append(line)
    online = pd.concat(
        [featurize(lines, parser) for lines in per_block.values()], ignore_index=True
    )
    pd.testing.assert_frame_equal(batch, online)


def test_counts_unknown_malformed_and_skipped(parser):
    lines = [
        *LINES,
        b"081111 120000 50 INFO dfs.X: A brand new kind of message for blk_77\r\n",
        b"not a header but mentions blk_77\r\n",
        b"081111 120001 51 INFO dfs.X: no block here\r\n",
    ]
    stats: Counter = Counter()
    df = featurize(lines, parser, stats).set_index("block_id")
    assert df.loc["blk_77", "unknown"] == 2 and df.loc["blk_77", "n_lines"] == 2
    assert stats["malformed_lines"] == 1
    # the fixture's own no-block line plus the one added here
    assert stats["lines_without_block"] == 2
    assert df["n_lines"].sum() == len(lines) - 2
    known = df.drop(index="blk_77")
    assert (known["unknown"] == 0).all()


def test_labels_and_x_helper(parser, tmp_path):
    split_log(LOG, LABELS, tmp_path, train=0.6, heldout=0.25)
    df = attach_labels(featurize(LINES, parser), tmp_path / "blocks.csv")
    labels = df.set_index("block_id")["label"]
    assert labels["blk_-1608999687919862906"] == 1
    assert labels["blk_38865049064139660"] == 0
    assert pd.isna(labels["blk_1000000000000000001"])  # unlabelled in the fixture
    x = to_x(df)
    assert "label" not in x.columns and "block_id" not in x.columns
    assert len(x.columns) == len(df.columns) - 2
