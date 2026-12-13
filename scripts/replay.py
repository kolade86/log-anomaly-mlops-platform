"""Replay held-out HDFS blocks through the inference API and measure it live.

    python scripts/replay.py                          # 2,000 blocks, 50 per request
    python scripts/replay.py --blocks 500 --rate 5    # at most 5 requests a second
    python scripts/replay.py --blocks 200 --compare-model artifacts/model
    python scripts/replay.py --port 8001             # the api-v7 preview (--profile compare)

Incident modes, all clearly SIMULATIONS (printed as such, and the k8s lines
say so themselves):

    --only-anomalies             send only labelled anomalies (an anomaly-rate spike)
    --corrupt-rate 0.3           turn 30% of the lines into message forms no
                                 template knows (the unknown-line rate, drift)
    --source k8s_live --synthetic 500
                                 500 synthetic Kubernetes-style lines, sent as
                                 time-window groups (unlabelled: no quality)

Reads data/splits/heldout.log (`dvc pull`s it if missing), takes the first
--blocks blocks in the order they appear (after skipping --skip), and sends
them to POST /detect with source=hdfs_replay, --batch blocks per request.
Each block is one group, with all its lines.

Writes one row per block (block_id, score, is_anomaly, unknown_lines,
n_lines, model_version, request_id) to --out, and prints a summary: blocks
sent, latency p50/p95/p99, and, joined with the labels in blocks.csv, the live
precision, recall, F1 and false-positive rate for the blocks sent.

--compare-model scores the same blocks with a local copy of the model (for
example the DVC output artifacts/model) and checks parity: scores within
PARITY_TOLERANCE (1e-9) match, since two CPUs can round the last bit
differently. A verdict that differs is a **boundary tie** when either score is
within the tolerance of the model's threshold (a block is flagged only when its
score is strictly above it), and a **mismatch** otherwise. Score or verdict
mismatches make the exit code 1. It needs MLflow installed (the `train` extra).
"""

from __future__ import annotations

import argparse
import csv
import json
import math
import random
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from log_anomaly.parsing.lines import block_id, strip_eol

ROOT = Path(__file__).resolve().parent.parent
HELDOUT = ROOT / "data" / "splits" / "heldout.log"
LABELS = ROOT / "data" / "splits" / "blocks.csv"
RESULTS_DIR = ROOT / ".replay"
PARITY_TOLERANCE = 1e-9
FIELDS = ["block_id", "score", "is_anomaly", "unknown_lines", "n_lines", "model_version",
          "request_id"]  # fmt: skip


def ensure_file(path: Path) -> None:
    if not path.exists():
        print(f"{path.relative_to(ROOT)} is missing: dvc pull", file=sys.stderr)
        subprocess.run(["dvc", "pull", str(path.relative_to(ROOT))], cwd=ROOT, check=True)


def read_blocks(path: Path, n: int, skip: int = 0, keep=None) -> dict[str, list[str]]:
    """The first n blocks of the file (after skipping `skip`), each with all its lines.
    `keep(block_id)`, if given, chooses which blocks count (the others are ignored)."""
    blocks: dict[str, list[str]] = {}
    passed: set[str] = set()
    with path.open("rb") as f:
        for raw in f:
            line = strip_eol(raw.decode("utf-8", errors="replace"))
            blk = block_id(line)
            if blk is None or (keep is not None and not keep(blk)):
                continue
            if blk in blocks:
                blocks[blk].append(line)
            elif blk not in passed:
                if len(passed) < skip:
                    passed.add(blk)
                elif len(blocks) < n:
                    blocks[blk] = [line]
    return blocks


def corrupt(blocks: dict[str, list[str]], rate: float, seed: int = 0) -> int:
    """SIMULATION: turn a share `rate` of the lines into message forms no template
    knows. The line keeps its header and block ID (so it still belongs to its
    block); only the message changes. Returns how many lines changed."""
    rng = random.Random(seed)
    changed = 0
    for blk, lines in blocks.items():
        for i, line in enumerate(lines):
            if rng.random() < rate:
                head = line.split(": ", 1)[0] if ": " in line else line[:40]
                token = "".join(rng.choices("abcdefghijklmnopqrstuvwxyz", k=6))
                lines[i] = f"{head}: SIMULATED-{token} unseen message form for {blk}"
                changed += 1
    return changed


K8S_EVENTS = (
    "kube-system/coredns [INFO] plugin/reload: Running configuration SHA512",
    "kube-system/kube-proxy [INFO] Syncing iptables rules",
    "default/web [ERROR] readiness probe failed: HTTP 503",
    "default/web [INFO] GET /healthz 200",
    "kube-system/aws-node [WARN] IPAMD: no available IP addresses",
    "argocd/application-controller [INFO] Reconciliation completed",
)


def synthetic_k8s(
    n_lines: int, per_window: int = 20, seed: int = 0, start: datetime | None = None
) -> dict[str, list[str]]:
    """SIMULATION: n synthetic Kubernetes-style log lines, grouped into one-minute
    windows of `per_window` lines (a group per window, as stage 13 will send them).
    Every line says it is simulated."""
    rng = random.Random(seed)
    start = start or datetime.now(UTC).replace(second=0, microsecond=0)
    groups: dict[str, list[str]] = {}
    for i in range(n_lines):
        ts = start + timedelta(minutes=i // per_window, seconds=(i % per_window) * 60 // per_window)
        window = f"k8s-window-{ts:%Y%m%dT%H%M}"
        groups.setdefault(window, []).append(
            f"{ts:%Y-%m-%dT%H:%M:%SZ} SIMULATED {rng.choice(K8S_EVENTS)}"
        )
    return groups  # fmt: skip


def with_port(url: str, port: int | None) -> str:
    if port is None:
        return url
    parts = urlsplit(url)
    return urlunsplit(parts._replace(netloc=f"{parts.hostname}:{port}"))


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


def anomaly_ids(path: Path) -> list[str]:
    with path.open(newline="", encoding="utf-8") as f:
        return [r["block_id"] for r in csv.DictReader(f) if r["label"] == "Anomaly"]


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
    config = json.loads((model_path / "artifacts" / "config.json").read_text(encoding="utf-8"))
    frame = pd.DataFrame(
        {
            "line": [line for lines in blocks.values() for line in lines],
            "block_id": [blk for blk, lines in blocks.items() for _ in lines],
        }
    )
    local = model.predict(frame).set_index("block_id")
    scored = {
        b: {"score": float(local.loc[b, "score"]), "is_anomaly": bool(local.loc[b, "is_anomaly"])}
        for b in blocks
    }
    api = [r for r in results if r["block_id"] in blocks]
    return parity(api, scored, float(config["threshold"]))


def parity(api: list[dict], local: dict[str, dict], threshold: float,
           tolerance: float = PARITY_TOLERANCE) -> dict:  # fmt: skip
    """Compare the API's scores and verdicts with local ones, block by block.

    A score matches when within `tolerance`. A differing verdict is a boundary tie
    when either score is within `tolerance` of the threshold (a last-bit rounding
    difference decides it), otherwise a mismatch. Ties are listed, not hidden.
    """
    diffs, score_mismatches, ties, verdict_mismatches = [], [], [], []
    for r in api:
        mine = local[r["block_id"]]
        diff = abs(float(r["score"]) - mine["score"])
        diffs.append(diff)
        if diff > tolerance:
            score_mismatches.append(r["block_id"])
        if bool(r["is_anomaly"]) != mine["is_anomaly"]:
            near = min(abs(float(r["score"]) - threshold), abs(mine["score"] - threshold))
            (ties if near <= tolerance else verdict_mismatches).append(r["block_id"])
    return {
        "blocks": len(api),
        "tolerance": tolerance,
        "threshold": threshold,
        "matching_scores": len(api) - len(score_mismatches),
        "identical_scores": sum(d == 0.0 for d in diffs),
        "max_abs_diff": max(diffs, default=float("nan")),
        "score_mismatches": score_mismatches,
        "boundary_ties": ties,
        "verdict_mismatches": verdict_mismatches,
        "ok": not score_mismatches and not verdict_mismatches,
    }


def parity_lines(p: dict) -> list[str]:
    """The parity summary, e.g. "200 match within 1e-09; 3 boundary ties (score = threshold)"."""
    lines = [
        f"{p['matching_scores']} of {p['blocks']} match within {p['tolerance']:g} "
        f"({p['identical_scores']} identical, max abs diff {p['max_abs_diff']:g}); "
        f"{len(p['boundary_ties'])} boundary ties (score = threshold {p['threshold']!r}); "
        f"{len(p['verdict_mismatches'])} verdict mismatches"
    ]
    for label, ids in (("boundary tie", p["boundary_ties"]),
                       ("SCORE MISMATCH", p["score_mismatches"]),
                       ("VERDICT MISMATCH", p["verdict_mismatches"])):  # fmt: skip
        lines += [f"  {label}: {b}" for b in ids[:10]]
        if len(ids) > 10:
            lines.append(f"  ... and {len(ids) - 10} more")
    return lines


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    ap.add_argument("--url", default="http://127.0.0.1:8000")
    ap.add_argument("--port", type=int, help="the API's port (overrides the --url port)")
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
    sim = ap.add_argument_group("incident simulations")
    sim.add_argument("--only-anomalies", action="store_true",
                     help="send only blocks labelled Anomaly (an anomaly-rate spike)")  # fmt: skip
    sim.add_argument("--corrupt-rate", type=float, default=0.0,
                     help="share of lines turned into unseen message forms")  # fmt: skip
    sim.add_argument("--synthetic", type=int, default=0,
                     help="with --source k8s_live: N synthetic Kubernetes-style lines")  # fmt: skip
    sim.add_argument("--per-window", type=int, default=20, help="synthetic lines per group")
    sim.add_argument("--seed", type=int, default=0)
    args = ap.parse_args(argv)
    if args.synthetic and args.source != "k8s_live":
        ap.error("--synthetic needs --source k8s_live")
    if args.synthetic and (args.only_anomalies or args.corrupt_rate or args.compare_model):
        ap.error("--synthetic sends k8s lines: no labels, corruption or parity")
    if not 0.0 <= args.corrupt_rate <= 1.0:
        ap.error("--corrupt-rate must be between 0 and 1")

    simulations = []
    t0 = time.perf_counter()
    if args.synthetic:
        blocks = synthetic_k8s(args.synthetic, args.per_window, args.seed)
        simulations.append(f"{args.synthetic} synthetic k8s_live lines in {len(blocks)} "
                           f"time-window groups")  # fmt: skip
        labelled = False
    else:
        for path in (args.lines, args.labels):
            ensure_file(path)
        keep = None
        if args.only_anomalies:
            anomalies = set(anomaly_ids(args.labels))
            keep = anomalies.__contains__
            simulations.append("only labelled anomalies (an anomaly-rate spike)")
        blocks = read_blocks(args.lines, args.blocks, args.skip, keep=keep)
        if args.corrupt_rate:
            changed = corrupt(blocks, args.corrupt_rate, args.seed)
            simulations.append(f"{changed} of {sum(map(len, blocks.values()))} lines corrupted "
                               f"(rate {args.corrupt_rate})")  # fmt: skip
        labelled = True
    read_seconds = time.perf_counter() - t0
    for s in simulations:
        print(f"SIMULATION: {s}")

    url = with_port(args.url, args.port).rstrip("/") + "/detect"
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
    q = (
        quality(results, load_labels(args.labels, {r["block_id"] for r in results}))
        if labelled
        else None
    )
    what = "synthetic k8s lines" if args.synthetic else args.lines.name
    print(f"replay of {what} to {url} (source={args.source})")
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
    if q is None:
        print("  live quality     n/a: k8s_live is unlabelled (it measures only the integration)")
    else:
        print(f"  live quality     {q['labelled_blocks']} labelled blocks, {q['anomalies']} "
              f"anomalies: precision {q['precision']:.4f}, recall {q['recall']:.4f}, "
              f"F1 {q['f1']:.4f}, FPR {q['fpr']:.4%}  (tp {q['tp']}, fp {q['fp']}, "
              f"fn {q['fn']}, tn {q['tn']})")  # fmt: skip
    print(f"  results          {out}")
    if args.compare_model:
        subset = dict(list(blocks.items())[: args.compare_blocks])
        p = compare(args.compare_model, subset, results)
        print(f"  parity           {p['blocks']} blocks vs {args.compare_model}: "
              f"{'ok' if p['ok'] else 'FAILED'}")  # fmt: skip
        for line in parity_lines(p):
            print(f"                   {line}")
        if not p["ok"]:
            return 1
    return 1 if errors else 0


if __name__ == "__main__":
    sys.exit(main())
