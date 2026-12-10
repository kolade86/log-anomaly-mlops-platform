"""Split one HDFS log line into its header fields, its content and its block ID.

    081109 203615 148 INFO dfs.DataNode$PacketResponder: Received block blk_... of size ...
    date   time   pid level component                   content

The block ID uses the same rule as the stage 1 split (imported, not copied),
so a line is grouped under the same block everywhere.
"""

from __future__ import annotations

import re
from dataclasses import dataclass

from log_anomaly.data.split import BLOCK_RE as _BLOCK_RE_BYTES

# The split's bytes regex, as a str regex: one definition of the block-ID rule.
BLOCK_RE = re.compile(_BLOCK_RE_BYTES.pattern.decode())
HEADER_RE = re.compile(r"^(\d{6}) (\d{6}) (\d+) ([A-Z]+) (\S+?): ?(.*)$")


@dataclass(frozen=True, slots=True)
class LogLine:
    date: str
    time: str
    pid: str
    level: str
    component: str
    content: str
    block_id: str | None


def strip_eol(line: str | bytes) -> str:
    """The line as text, without its line ending (HDFS.log uses CRLF)."""
    if isinstance(line, bytes):
        line = line.decode("utf-8", errors="replace")
    return line.rstrip("\r\n")


def block_id(line: str) -> str | None:
    """The line's first block ID, or None."""
    m = BLOCK_RE.search(line)
    return m.group() if m else None


def parse_line(line: str | bytes) -> LogLine | None:
    """The line's fields, or None if it has no valid header (malformed). Never raises."""
    text = strip_eol(line)
    m = HEADER_RE.match(text)
    if not m:
        return None
    return LogLine(*m.groups(), block_id=block_id(text))
