from pathlib import Path

import pytest

from log_anomaly import patterns
from log_anomaly.data import split
from log_anomaly.parsing.lines import BLOCK_RE, parse_line, strip_eol
from log_anomaly.parsing.templates import Masker, Parser, fit, load_params, write_artifact

FIXTURES = Path(__file__).parent / "fixtures"
LOG = FIXTURES / "hdfs_sample.log"
PARAMS = load_params(Path(__file__).parent.parent / "params.yaml")


@pytest.fixture(scope="module")
def fitted():
    return fit(LOG.read_bytes().splitlines(keepends=True), PARAMS)


def test_header_with_crlf():
    line = (
        b"081109 203615 148 INFO dfs.DataNode$PacketResponder: Received block blk_-5 of size 9\r\n"
    )
    p = parse_line(line)
    assert (p.date, p.time, p.pid, p.level) == ("081109", "203615", "148", "INFO")
    assert p.component == "dfs.DataNode$PacketResponder"
    assert p.content == "Received block blk_-5 of size 9"  # no \r left
    assert p.block_id == "blk_-5"
    assert strip_eol("a\r\n") == "a"


@pytest.mark.parametrize("line", [b"", b"\r\n", b"garbage", "081109 INFO no pid: x", b"\xff\xfe"])
def test_malformed_line_returns_none(line):
    assert parse_line(line) is None


def test_block_rule_is_shared_with_the_split():
    assert BLOCK_RE is patterns.BLOCK_RE
    assert split.BLOCK_RE is patterns.BLOCK_RE_BYTES
    assert parse_line("081109 204106 29 INFO x: delete  blk_7 blk_-8").block_id == "blk_7"


def test_masking():
    mask = Masker(PARAMS["masks"])
    assert mask("block blk_-1608999687919862906 and blk_7") == "block <BLK> and <BLK>"
    assert mask("src: /10.250.19.102:54106 dest: /10.250.19.102") == "src: /<IP> dest: /<IP>"
    assert mask("size 67108864, part-00590 _task_2008_0001_m") == (
        "size <NUM>, part-<NUM> _task_<NUM>_<NUM>_m"
    )
    assert mask("DataNode2 x86") == "DataNode2 x86"  # numbers inside words stay


def test_block_mask_must_match_the_block_rule():
    with pytest.raises(ValueError, match="block-ID rule"):
        Masker([{"mask": "<BLK>", "pattern": r"blk_\d+"}])


def test_fit_then_match(fitted):
    parser = fitted.parser
    assert parser.match("Receiving block blk_42 src: /1.2.3.4:5 dest: /1.2.3.4:6") is not None
    assert parser.match("A brand new kind of message 7") is None
    assert fitted.stats["train_lines_unmatched_after_freeze"] == 0


def test_match_never_adds_templates(fitted, tmp_path):
    parser = fitted.parser
    before = [(t.id, t.text) for t in parser.templates]
    for i in range(50):
        assert parser.match(f"Unseen pattern number {i} with words {'x' * i}") is None
    assert [(t.id, t.text) for t in parser.templates] == before
    assert not hasattr(parser, "add_log_message")


def test_ids_are_deterministic(tmp_path):
    lines = LOG.read_bytes().splitlines(keepends=True)
    for run in ("a", "b"):
        write_artifact(fit(lines, PARAMS), tmp_path / run)
    for name in ("templates.json", "parser.json"):
        assert (tmp_path / "a" / name).read_bytes() == (tmp_path / "b" / name).read_bytes()


def test_ids_ordered_by_train_count(fitted):
    counts = [t.train_count for t in fitted.parser.templates]
    assert counts == sorted(counts, reverse=True)
    assert [t.id for t in fitted.parser.templates] == [f"E{i}" for i in range(1, len(counts) + 1)]


def test_loaded_parser_matches_like_the_fitted_one(fitted, tmp_path):
    write_artifact(fitted, tmp_path)
    loaded = Parser.load(tmp_path)
    assert loaded.version == fitted.parser.version
    for line in LOG.read_bytes().splitlines():
        p = parse_line(line)
        assert loaded.match(p.content) == fitted.parser.match(p.content)
