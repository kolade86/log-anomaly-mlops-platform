"""Split HDFS.log by time, by block, into train / held-out / CT.

    python -m log_anomaly.data.split

Each line belongs to the block in its first `blk_-?\\d+` match. A block's
first-seen time is its earliest line. Blocks are sorted by first-seen time
(block ID breaks ties) and cut by the fractions in params.yaml; every line
then goes to its block's split, in the original order, so no block is split
across parts. Lines with no block ID or no leading timestamp are dropped and
counted. The log is streamed twice; only the per-block table is held in memory.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import yaml

from log_anomaly.patterns import BLOCK_RE_BYTES as BLOCK_RE

SPLITS = ("train", "heldout", "ct")
TS_RE = re.compile(rb"^(\d{6}) (\d{6})(?=\s)")
TS_FORMAT = "%y%m%d %H%M%S"


def parse_timestamp(line: bytes) -> datetime | None:
    """The line's leading `yymmdd HHMMSS`, e.g. b"081109 203615 ..." -> 2008-11-09 20:36:15."""
    m = TS_RE.match(line)
    if not m:
        return None
    try:
        return datetime.strptime(f"{m[1].decode()} {m[2].decode()}", TS_FORMAT)
    except ValueError:
        return None


def block_id(line: bytes) -> str | None:
    """The line's first block ID, or None."""
    m = BLOCK_RE.search(line)
    return m.group().decode() if m else None


def assign_splits(first_seen: dict[str, datetime], train: float, heldout: float) -> dict[str, str]:
    """Sort blocks by (first-seen, block ID) and cut them by the fractions."""
    if not (train > 0 and heldout > 0 and train + heldout < 1):
        raise ValueError(
            f"need 0 < train, 0 < heldout, train + heldout < 1; got {train}, {heldout}"
        )
    order = sorted(first_seen, key=lambda b: (first_seen[b], b))
    n = len(order)
    n_train = int(n * train)
    n_train_heldout = int(n * (train + heldout))
    return {
        b: "train" if i < n_train else "heldout" if i < n_train_heldout else "ct"
        for i, b in enumerate(order)
    }


def read_labels(path: Path) -> dict[str, str]:
    """BlockId -> Label (Normal / Anomaly) from the Loghub labels file."""
    with path.open(newline="", encoding="utf-8") as f:
        return {row["BlockId"]: row["Label"] for row in csv.DictReader(f)}


@dataclass
class Scan:
    first_seen: dict[str, datetime]
    lines: int
    dropped_no_block: int
    dropped_no_timestamp: int


def scan(lines: Iterable[bytes]) -> Scan:
    """Pass 1: each block's first-seen time, and the dropped-line counts."""
    first_seen: dict[str, datetime] = {}
    raw_first: dict[str, bytes] = {}  # compare the raw "yymmdd HHMMSS" bytes: same order
    total = no_block = no_ts = 0
    for line in lines:
        total += 1
        blk = BLOCK_RE.search(line)
        if not blk:
            no_block += 1
            continue
        ts = TS_RE.match(line)
        if not ts:
            no_ts += 1
            continue
        b, key = blk.group(), ts.group()
        if b not in raw_first or key < raw_first[b]:
            raw_first[b] = key
    for b, key in raw_first.items():
        when = parse_timestamp(key + b" ")
        if when is None:
            raise ValueError(f"invalid timestamp {key!r} for block {b.decode()}")
        first_seen[b.decode()] = when
    return Scan(first_seen, total, no_block, no_ts)


def split_log(
    log_path: Path, labels_path: Path, out_dir: Path, train: float, heldout: float
) -> dict:
    """Write the split files and blocks.csv; return the summary."""
    with log_path.open("rb") as f:
        s = scan(f)
    split_of = assign_splits(s.first_seen, train, heldout)
    labels = read_labels(labels_path)

    out_dir.mkdir(parents=True, exist_ok=True)
    stats = {
        name: {"lines": 0, "blocks": 0, "anomalies": 0, "first": None, "last": None}
        for name in SPLITS
    }

    # Pass 2: every kept line to its block's split, in the original order.
    outs = {name: (out_dir / f"{name}.log").open("wb") for name in SPLITS}
    try:
        with log_path.open("rb") as f:
            for line in f:
                blk = BLOCK_RE.search(line)
                if not blk or not TS_RE.match(line):
                    continue
                name = split_of[blk.group().decode()]
                outs[name].write(line)
                stats[name]["lines"] += 1
    finally:
        for out in outs.values():
            out.close()

    unlabelled = 0
    order = sorted(s.first_seen, key=lambda b: (s.first_seen[b], b))
    with (out_dir / "blocks.csv").open("w", newline="", encoding="utf-8") as f:
        w = csv.writer(f, lineterminator="\n")
        w.writerow(["block_id", "first_seen", "label", "split"])
        for b in order:
            name, when, label = split_of[b], s.first_seen[b], labels.get(b, "")
            w.writerow([b, when.isoformat(sep=" "), label, name])
            st = stats[name]
            st["blocks"] += 1
            st["anomalies"] += label == "Anomaly"
            unlabelled += label == ""
            st["first"] = st["first"] or when
            st["last"] = when

    summary = {
        "params": {"train": train, "heldout": heldout, "ct": round(1 - train - heldout, 10)},
        "total": {
            "lines": s.lines,
            "blocks": len(s.first_seen),
            "anomalies": sum(st["anomalies"] for st in stats.values()),
        },
        "dropped_lines": {
            "no_block_id": s.dropped_no_block,
            "no_timestamp": s.dropped_no_timestamp,
        },
        "unlabelled_blocks": unlabelled,
        "labelled_blocks_not_in_log": len(labels.keys() - s.first_seen.keys()),
        "splits": {
            name: {
                "lines": st["lines"],
                "blocks": st["blocks"],
                "anomalies": st["anomalies"],
                "anomaly_rate": round(st["anomalies"] / st["blocks"], 6) if st["blocks"] else 0.0,
                "first_seen_from": st["first"].isoformat(sep=" ") if st["first"] else None,
                "first_seen_to": st["last"].isoformat(sep=" ") if st["last"] else None,
            }
            for name, st in stats.items()
        },
    }
    # LF on every OS, so the output is byte-identical wherever the stage runs.
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n", encoding="utf-8", newline="\n"
    )
    return summary


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--log", type=Path, default=Path("data/raw/HDFS.log"))
    parser.add_argument("--labels", type=Path, default=Path("data/raw/anomaly_label.csv"))
    parser.add_argument("--out", type=Path, default=Path("data/splits"))
    parser.add_argument("--params", type=Path, default=Path("params.yaml"))
    args = parser.parse_args(argv)
    params = yaml.safe_load(args.params.read_text(encoding="utf-8"))["split"]
    summary = split_log(args.log, args.labels, args.out, params["train"], params["heldout"])
    print(json.dumps(summary["splits"], indent=2))


if __name__ == "__main__":
    main()
