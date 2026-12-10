"""Replay held-out HDFS blocks through the inference API and measure it live.

    python scripts/replay.py                          # 2,000 blocks, 50 per request
    python scripts/replay.py --blocks 500 --rate 5    # at most 5 requests a second
    python scripts/replay.py --blocks 200 --compare-model artifacts/model

Reads data/splits/heldout.log (`dvc pull`s it if missing), takes the first
--blocks blocks in the order they appear (after skipping --skip), and sends
them to POST /detect with source=hdfs_replay, --batch blocks per request.
Each block is one group, with all its lines.

Writes one row per block (block_id, score, is_anomaly, unknown_lines,
n_lines, model_version, request_id) to --out, and prints a summary: blocks
sent, latency p50/p95/p99, and, joined with the labels in blocks.csv, the live
precision, recall, F1 and false-positive rate for the blocks sent.

--compare-model scores the same blocks with a local copy of the model (for
example the DVC output artifacts/model) and reports whether the API's scores
are identical (parity). It needs MLflow installed (the `train` extra).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path

from log_anomaly.parsing.lines import block_id, strip_eol

ROOT = Path(__file__).resolve().parent.parent
HELDOUT = ROOT / "data" / "splits" / "heldout.log"
LABELS = ROOT / "data" / "splits" / "blocks.csv"
RESULTS_DIR = ROOT / ".replay"
FIELDS = ["block_id", "score", "is_anomaly", "unknown_lines", "n_lines", "model_version",
          "request_id"]  # fmt: skip


def ensure_file(path: Path) -> None:
    if not path.exists():
        print(f"{path.relative_to(ROOT)} is missing: dvc pull", file=sys.stderr)
        subprocess.run(["dvc", "pull", str(path.relative_to(ROOT))], cwd=ROOT, check=True)


def read_blocks(path: Path, n: int, skip: int = 0) -> dict[str, list[str]]:
    """The first n blocks of the file (after skipping `skip`), each with all its lines."""
    blocks: dict[str, list[str]] = {}
    passed: set[str] = set()
    with path.open("rb") as f:
        for raw in f:
            line = strip_eol(raw.decode("utf-8", errors="replace"))
            blk = block_id(line)
            if blk is None:
                continue
            if blk in blocks:
                blocks[blk].append(line)
            elif blk not in passed:
                if len(passed) < skip:
                    passed.add(blk)
                elif len(blocks) < n:
                    blocks[blk] = [line]
    return blocks


def batches(blocks: dict[str, list[str]], size: int, max_lines: int):
    """Groups of up to `size` blocks and `max_lines` lines (the API's limits)."""
    batch, lines = [], 0
    for blk, blk_lines in blocks.items():
        if batch and (len(batch) == size or lines + len(blk_lines) > max_lines):
            yield batch
            batch, lines = [], 0
        batch.append({"id": blk, "lines": blk_lines})
        lines += len(blk_lines)
    if batch:
        yield batch


def post(url: str, body: dict, timeout: float) -> tuple[int, dict]:
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data, {"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            return resp.status, json.loads(resp.read())
    except urllib.error.HTTPError as err:
        return err.code, {"detail": err.read().decode(errors="replace")[:300]}


def percentile(values: list[float], q: float) -> float:
    """Nearest-rank percentile."""
    ordered = sorted(values)
    return ordered[max(0, math.ceil(q / 100 * len(ordered)) - 1)]


def load_labels(path: Path, ids: set[str]) -> dict[str, int]:
    with path.open(newline="", encoding="utf-8") as f:
        return {
            r["block_id"]: int(r["label"] == "Anomaly")
            for r in csv.DictReader(f)
            if r["block_id"] in ids and r["label"] in ("Anomaly", "Normal")
        }


def quality(results: list[dict], labels: dict[str, int]) -> dict:
    c = Counter()
    for r in results:
        if r["block_id"] in labels:
            c[(bool(r["is_anomaly"]), labels[r["block_id"]] == 1)] += 1
    tp, fp, fn, tn = c[(True, True)], c[(True, False)], c[(False, True)], c[(False, False)]
    precision = tp / (tp + fp) if tp + fp else float("nan")
    recall = tp / (tp + fn) if tp + fn else float("nan")
    f1 = 2 * precision * recall / (precision + recall) if tp else 0.0
    return {
        "labelled_blocks": tp + fp + fn + tn,
        "anomalies": tp + fn,
        "tp": tp, "fp": fp, "fn": fn, "tn": tn,
        "precision": precision, "recall": recall, "f1": f1,
        "fpr": fp / (fp + tn) if fp + tn else float("nan"),
    }  # fmt: skip


def compare(model_path: Path, blocks: dict[str, list[str]], results: list[dict]) -> dict:
    """Score the blocks with a local copy of the model; compare with the API's results."""
    import mlflow.pyfunc
    import pandas as pd

    model = mlflow.pyfunc.load_model(str(model_path))
    frame = pd.DataFrame(
        {
            "line": [line for lines in blocks.values() for line in lines],
            "block_id": [blk for blk, lines in blocks.items() for _ in lines],
        }
    )
    local = model.predict(frame).set_index("block_id")
    api = {r["block_id"]: r for r in results if r["block_id"] in blocks}
    diffs = [abs(api[b]["score"] - float(local.loc[b, "score"])) for b in api]
    return {
        "blocks": len(api),
        "identical_scores": sum(d == 0.0 for d in diffs),
        "max_abs_diff": max(diffs, default=float("nan")),
        "same_is_anomaly": sum(
            api[b]["is_anomaly"] == bool(local.loc[b, "is_anomaly"]) for b in api
        ),  # fmt: skip
    }


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--blocks", type=int, default=2000, help="how many blocks to send")
    ap.add_argument("--skip", type=int, default=0, help="blocks to skip first")
    ap.add_argument("--batch", type=int, default=50, help="blocks per request")
    ap.add_argument("--max-lines", type=int, default=20_000, help="lines per request, at most")
    ap.add_argument("--rate", type=float, default=0.0, help="requests per second (0: no limit)")
    ap.add_argument("--source", default="hdfs_replay", choices=["hdfs_replay", "k8s_live"])
    ap.add_argument("--lines", type=Path, default=HELDOUT)
    ap.add_argument("--labels", type=Path, default=LABELS)
    ap.add_argument("--out", type=Path, help="results CSV (default: .replay/<time>.csv)")
    ap.add_argument("--timeout", type=float, default=60.0)
    ap.add_argument("--compare-model", type=Path, help="a local model to check parity against")
    ap.add_argument("--compare-blocks", type=int, default=200, help="blocks to compare")
    args = ap.parse_args(argv)

    for path in (args.lines, args.labels):
        ensure_file(path)
    t0 = time.perf_counter()
    blocks = read_blocks(args.lines, args.blocks, args.skip)
    read_seconds = time.perf_counter() - t0

    url = args.url.rstrip("/") + "/detect"
    results, latencies, errors, versions = [], [], Counter(), Counter()
    start = time.perf_counter()
    for i, batch in enumerate(batches(blocks, args.batch, args.max_lines)):
        if args.rate > 0:
            time.sleep(max(0.0, start + i / args.rate - time.perf_counter()))
        sent = time.perf_counter()
        status, body = post(url, {"source": args.source, "groups": batch}, args.timeout)
        latencies.append(time.perf_counter() - sent)
        if status != 200:
            errors[status] += 1
            print(f"request {i}: HTTP {status}: {body.get('detail')}", file=sys.stderr)
            continue
        versions[body["model_version"]] += 1
        for g in body["groups"]:
            results.append(
                {
                    "block_id": g["id"],
                    "score": g["score"],
                    "is_anomaly": g["is_anomaly"],
                    "unknown_lines": g["unknown_lines"],
                    "n_lines": g["n_lines"],
                    "model_version": body["model_version"],
                    "request_id": body["request_id"],
                }  # fmt: skip
            )
    elapsed = time.perf_counter() - start

    out = args.out or RESULTS_DIR / f"{datetime.now(UTC):%Y%m%dT%H%M%SZ}-{args.source}.csv"
    out.parent.mkdir(parents=True, exist_ok=True)
    with out.open("w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, FIELDS)
        writer.writeheader()
        writer.writerows(results)

    ms = [x * 1000 for x in latencies]
    lines = sum(r["n_lines"] for r in results)
    unknown = sum(r["unknown_lines"] for r in results)
    q = quality(results, load_labels(args.labels, {r["block_id"] for r in results}))
    print(f"replay of {args.lines.name} to {url} (source={args.source})")
    print(f"  blocks read      {len(blocks)} (skipped {args.skip}; read in {read_seconds:.1f} s)")
    print(f"  blocks scored    {len(results)} in {len(latencies)} requests, "
          f"{sum(errors.values())} failed {dict(errors) or ''}")  # fmt: skip
    print(f"  model versions   {dict(versions)}")
    print(f"  duration         {elapsed:.1f} s ({len(results) / elapsed:.0f} blocks/s, "
          f"{lines / elapsed:.0f} lines/s)")  # fmt: skip
    if ms:
        print(f"  latency/request  p50 {percentile(ms, 50):.0f} ms, p95 {percentile(ms, 95):.0f} "
              f"ms, p99 {percentile(ms, 99):.0f} ms (max {max(ms):.0f} ms; {args.batch} blocks, "
              f"~{lines / max(len(latencies), 1):.0f} lines per request)")  # fmt: skip
    print(f"  lines            {lines}, unknown {unknown} ({unknown / max(lines, 1):.3%})")
    print(f"  live quality     {q['labelled_blocks']} labelled blocks, {q['anomalies']} anomalies: "
          f"precision {q['precision']:.4f}, recall {q['recall']:.4f}, F1 {q['f1']:.4f}, "
          f"FPR {q['fpr']:.4%}  (tp {q['tp']}, fp {q['fp']}, fn {q['fn']}, "
          f"tn {q['tn']})")  # fmt: skip
    print(f"  results          {out}")
    if args.compare_model:
        subset = dict(list(blocks.items())[: args.compare_blocks])
        p = compare(args.compare_model, subset, results)
        print(f"  parity           {p['blocks']} blocks vs {args.compare_model}: "
              f"{p['identical_scores']} identical scores (max abs diff {p['max_abs_diff']:g}), "
              f"{p['same_is_anomaly']} same is_anomaly")  # fmt: skip
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
