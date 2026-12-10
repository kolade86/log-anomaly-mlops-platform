import hashlib

import pytest

from log_anomaly.data.download import ChecksumError, verify_file

CONTENT = b"081109 203615 148 INFO line one\n081109 203616 149 INFO line two\n"


@pytest.fixture
def sample(tmp_path):
    path = tmp_path / "sample.log"
    path.write_bytes(CONTENT)
    return path


def expected(**overrides):
    values = {
        "size": len(CONTENT),
        "sha256": hashlib.sha256(CONTENT).hexdigest(),
        "md5": hashlib.md5(CONTENT).hexdigest(),
        "lines": 2,
    }
    return values | overrides


def test_matching_file_is_accepted(sample):
    stats = verify_file(sample, expected())
    assert stats.lines == 2


@pytest.mark.parametrize(
    "key,value",
    [("sha256", "0" * 64), ("md5", "0" * 32), ("size", len(CONTENT) + 1), ("lines", 3)],
)
def test_wrong_value_is_refused(sample, key, value):
    with pytest.raises(ChecksumError, match=key):
        verify_file(sample, expected(**{key: value}))


def test_changed_file_is_refused(sample):
    pinned = expected()
    sample.write_bytes(CONTENT.replace(b"one", b"0ne"))  # same size, different bytes
    with pytest.raises(ChecksumError, match="sha256"):
        verify_file(sample, pinned)


def test_missing_file_is_refused(tmp_path):
    with pytest.raises(ChecksumError, match="missing"):
        verify_file(tmp_path / "absent.log", expected())
