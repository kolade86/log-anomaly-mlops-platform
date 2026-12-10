"""Patterns shared by the data split, the parser and the features.

Kept apart so the serving side can import the parser without importing the
data-splitting code. A line's block ID is the first match of BLOCK_ID_PATTERN.
"""

import re

BLOCK_ID_PATTERN = r"blk_-?\d+"
BLOCK_RE = re.compile(BLOCK_ID_PATTERN)  # for text
BLOCK_RE_BYTES = re.compile(BLOCK_ID_PATTERN.encode())  # for raw bytes (the split)
