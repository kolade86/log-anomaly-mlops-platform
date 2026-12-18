"""Template-count features per block.

    python -m log_anomaly.features.counts    featurize the three splits into
                                             data/features/{train,heldout,ct}.parquet

`featurize` is the one core function. A whole split file (batch, training) and
the lines of one block (online, the API) go through it alike, so training and
serving can't drift apart. Each row is a block: `block_id`, one count column
per template E1..En in fixed ID order, `unknown` (lines matching no template,
or with no valid header) and `n_lines`.

The `label` column (1 = anomaly, 0 = normal) is attached separately, from
data/splits/blocks.csv, and is for evaluation only: never a model input. Use
`to_x` to get the model inputs without `block_id` and `label`.

The CT rows come from the *published* CT slice, data/ct/ct.log (tracked by
data/ct.dvc), not from the split's data/splits/ct.log. Until the slice is
published that file is empty, and ct.parquet has no rows; once published it
must match the split's CT counts exactly.
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from collections import Counter
from collections.abc import Iterable
from pathlib import Path

import pandas as pd

from log_anomaly.parsing.lines import block_id, parse_line, strip_eol
from log_anomaly.parsing.templates import Parser

SPLITS = ("train", "heldout", "ct")
ID_COLUMNS = ("block_id", "label")


def feature_columns(parser: Parser) -> list[str]:
    """The model's input columns, in fixed order."""
    return [*parser.ids, "unknown", "n_lines"]


def featurize(
    lines: Iterable[str | bytes],
    parser: Parser,
    stats: Counter | None = None,
    block_ids: Iterable[str | None] | None = None,
) -> pd.DataFrame:
    """One row per block, in the order blocks first appear in `lines`.

    Each line's block is the first block ID in it, unless `block_ids` gives one
    per line (the API's optional `block_id` column; None or "" means extract
    it). Lines without a block ID are skipped. If `stats` is given, it receives
    the counts of lines, unknown lines, malformed lines and lines without a block.
    """
    columns = feature_columns(parser)
    col = {tid: i for i, tid in enumerate(parser.ids)}
    unknown, n_lines = len(parser.ids), len(parser.ids) + 1
    rows: dict[str, list[int]] = {}
    s = stats if stats is not None else Counter()
    given = iter(block_ids) if block_ids is not None else None
    for line in lines:
        s["lines"] += 1
        parsed = parse_line(line)
        if parsed is None:
            s["malformed_lines"] += 1
            blk, index = block_id(strip_eol(line)), unknown
        else:
            blk = parsed.block_id
            tid = parser.match(parsed.content)
            index = unknown if tid is None else col[tid]
        if given is not None:
            blk = next(given) or blk
        if blk is None:
            s["lines_without_block"] += 1
            continue
        s["unknown_lines"] += index == unknown
        row = rows.get(blk)
        if row is None:
            row = rows[blk] = [0] * len(columns)
        row[index] += 1
        row[n_lines] += 1

    df = pd.DataFrame(list(rows.values()), columns=columns, dtype="int64")
    df.insert(0, "block_id", pd.Series(list(rows), dtype="str"))
    return df


def attach_labels(df: pd.DataFrame, blocks_csv: Path) -> pd.DataFrame:
    """Add `label` (1 = anomaly, 0 = normal; evaluation only) from blocks.csv."""
    blocks = pd.read_csv(blocks_csv, usecols=["block_id", "label"], dtype="str")
    labels = blocks.set_index("block_id")["label"].map({"Anomaly": 1, "Normal": 0})
    out = df.copy()
    out["label"] = out["block_id"].map(labels).astype("Int8")
    return out


def to_x(df: pd.DataFrame) -> pd.DataFrame:
    """The model inputs: every column except `block_id` and `label`."""
    return df.drop(columns=[c for c in ID_COLUMNS if c in df.columns])


def _dump(obj: dict, path: Path) -> None:
    path.write_text(json.dumps(obj, indent=2) + "\n", encoding="utf-8", newline="\n")


def main(argv: list[str] | None = None) -> None:
    ap = argparse.ArgumentParser(description="Featurize the three splits.")
    ap.add_argument("--parser", type=Path, default=Path("artifacts/parser"))
    ap.add_argument("--splits", type=Path, default=Path("data/splits"))
    ap.add_argument("--ct", type=Path, default=Path("data/ct/ct.log"), help="published CT slice")
    ap.add_argument("--out", type=Path, default=Path("data/features"))
    args = ap.parse_args(argv)

    parser = Parser.load(args.parser)
    stage1 = json.loads((args.splits / "summary.json").read_text(encoding="utf-8"))["splits"]
    args.out.mkdir(parents=True, exist_ok=True)

    summary: dict = {"parser_version": parser.version, "n_templates": len(parser.ids)}
    per_split, timing = {}, {}
    for name in SPLITS:
        start = time.perf_counter()
        stats: Counter = Counter()
        source = args.ct if name == "ct" else args.splits / f"{name}.log"
        with source.open("rb") as f:
            df = featurize(f, parser, stats)
        df = attach_labels(df, args.splits / "blocks.csv")
        df.to_parquet(args.out / f"{name}.parquet", index=False, engine="pyarrow")
        seconds = time.perf_counter() - start

        rows, anomalies = len(df), int(df["label"].sum())
        expected = stage1[name]
        published = name != "ct" or rows > 0  # an empty CT slice: not published yet
        checks = {
            "rows": (rows, expected["blocks"]),
            "anomalies": (anomalies, expected["anomalies"]),
            "lines": (int(df["n_lines"].sum()), expected["lines"]),
        }
        if not published:
            checks = {}
        for what, (got, want) in checks.items():
            if got != want:
                raise SystemExit(f"{name}: {what} is {got}, but stage 1 has {want}")
        per_split[name] = {
            "rows": rows,
            "lines": stats["lines"],
            "unknown_lines": stats["unknown_lines"],
            "unknown_rate": round(stats["unknown_lines"] / stats["lines"], 8) if rows else 0.0,
            "malformed_lines": stats["malformed_lines"],
            "lines_without_block": stats["lines_without_block"],
            "unlabelled_rows": int(df["label"].isna().sum()),
            "anomalies": anomalies,
            "anomaly_rate": round(anomalies / rows, 6) if rows else 0.0,
            "matches_stage1": published,
            "published": published,
        }
        timing[name] = {
            "seconds": round(seconds, 1),
            "lines_per_second": round(stats["lines"] / seconds) if seconds else 0,
        }
        print(f"{name}: {rows} rows, {stats['lines']} lines in {seconds:.1f} s", file=sys.stderr)

    summary["splits"] = per_split
    _dump(summary, args.out / "features_summary.json")
    total_lines = sum(s["lines"] for s in per_split.values())
    total_seconds = sum(t["seconds"] for t in timing.values())
    timing["total"] = {
        "seconds": round(total_seconds, 1),
        "lines_per_second": round(total_lines / total_seconds),
    }
    _dump(timing, args.out / "features_timing.json")
    json.dump({"summary": summary, "timing": timing}, sys.stdout, indent=2)
    print()


if __name__ == "__main__":
    main()
