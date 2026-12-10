# Stage 6: the FastAPI inference service (10 Dec 2026)

The API (`src/log_anomaly/api/`) serves **one pinned model version** from the
MLflow registry (`MODEL_VERSION`, required). It isn't ready until that exact
version is resolved, gate-checked, loaded with pickle loading off and warmed up
on its own input example. Every response and metric carries the version that
answered. The image (`docker/api/Dockerfile`) holds no model.

Image built from the working tree on top of `0d5e8e4` (`GIT_SHA=0d5e8e4-dirty`,
as `/info` shows); the final commit's SHA is baked in by CI.

## Checks

| # | Check | Expected | Observed |
|---|---|---|---|
| 1 | `docker compose up -d --wait`, all services | the API becomes ready on v1; `/info` shows v1 | whole stack ready in **38.4 s**. The API: container start → ready in **11.7 s** (7.0 s Python start-up and imports, **4.7 s** to resolve, check, download, load and warm up v1). `/health/ready` 200, `/info` v1, run `39502fd6`, parser `3a9ebcec2e195f80`, threshold 0.6893 |
| 2 | Replay 2,000 held-out blocks | all scored by v1; latency and live quality reported | 2,000 blocks in 40 requests (50 blocks, ~669 lines each), **0 failed**, all `model_version` 1. Latency **p50 30 ms, p95 59 ms, p99 131 ms**. Live: precision 0.552, recall 0.914, **F1 0.688**, FPR 1.32% (35 anomalies among the 2,000) |
| 2b | Parity on 200 of them | API scores equal `artifacts/model`'s for the same blocks | **200 of 200 identical scores** (max abs diff 0), 200 of 200 same `is_anomaly` |
| 3 | `MODEL_VERSION=6`, `docker compose up -d api` | `/info` shows v6; same scores (v6 ties v1) | ready in 22.8 s (v6 loaded in 9.4 s); `/info` v6, run `a6b3d7fe`. The same 2,000 blocks: **2,000 of 2,000 identical scores and `is_anomaly`**, every response `model_version` 6 |
| 4 | `MODEL_VERSION=999` | never ready, 503 with the reason; the process stays up | `/health/ready` **503** "RESOURCE_DOES_NOT_EXIST: Model Version (name=log-anomaly-detector, version=999) not found"; `/detect` 503 with the same reason; `/health/live` 200; container running, 0 restarts; `log_anomaly_ready 0`. Restored to 1: ready |
| 5 | `/metrics` | `model_info`, predictions by version and source, unknown-line counters; no group ID in any label | `log_anomaly_model_info{name,parser_version,run_id,version="1"} 1`; predictions 484 normal + 16 anomaly (`hdfs_replay`), 1 anomaly (`k8s_live`); unknown lines 0 (`hdfs_replay`), 1 (`k8s_live`); `blk_` appears 0 times in `/metrics` |
| 6 | Image, memory, Trivy | well under 1 GB; scan summary | **471 MB**. API memory **~202 MiB** idle and while replaying 20,000 blocks. Trivy 0.77.0: **0 CRITICAL, 47 HIGH, none with a fix available**, all in Debian packages; **0 in Python packages**. CI gate (CRITICAL with a fix): pass |

A larger replay (20,000 blocks, 400 requests) gave p50 32 ms, p95 54 ms, p99
129 ms, about 1,350 blocks a second, and live F1 0.486 (precision 0.723,
recall 0.366, 778 anomalies). That's close to the held-out benchmark (F1
0.536). The first 2,000 blocks are a small, easier sample.

The prediction log has one JSON line per group (request ID, group ID, score,
`is_anomaly`, unknown lines, model version, source, timestamp), and never the
raw lines (`05-request-and-metrics.txt`).

## What the image holds

| Part | Size |
|---|---|
| Base `python:3.12.16-slim-trixie` (pinned by digest) | 119 MB |
| Debian security updates (`apt-get upgrade`) | 34 MB |
| `/opt/venv`: the package with the `serve` extra | 330 MB on disk (318 MB layer) |
| ... of which SciPy (pulled in by scikit-learn) | 111 MB |
| ... NumPy | 53 MB |
| ... pandas | 45 MB |
| ... scikit-learn | 37 MB |
| ... mlflow-skinny, databricks-sdk, cryptography | 46 MB |

The scientific stack the model needs (scikit-learn, SciPy, NumPy, pandas) is
about three quarters of the venv. The serving tools (FastAPI, uvicorn,
pydantic, prometheus-client) are a few MB.

## Every install still works (`07-installs.txt`)

| Install | Result |
|---|---|
| Development: `pip install -e ".[train,serve]" -r requirements-dev.txt` | 159 passed, 1 skipped |
| Serving: `pip install ".[serve]"` in a clean venv | 59 packages; no Drain3, DVC, Airflow, full MLflow, matplotlib or pyarrow; the API imports |
| The API image | the same check inside it (read-only root filesystem) |
| The Airflow image (pipeline venv now `.[train]`) | MLflow 3.18.1, DVC 3.67.1, Drain3 and the training modules import; 6 DAG-integrity tests pass |

## Found

**The pipeline fails on `main` without `force_train`** (`08-found-train-dry-run.txt`):

- **Symptom:** a DAG run with `git_ref=main` and `force_train=false` failed at
  `train`, 3 tries. The cause is on `main` already; this branch doesn't
  introduce it.
  - The train stage depends on all of `src/log_anomaly`.
  - The last `dvc.lock` refresh (`e532659`) predates stage 5's final
    `train.py` change (`39bc16a`), so DVC sees train as changed.
  - For a changed stage, the task's decision step (`dvc repro --dry
    --allow-missing`) fails on the missing input files instead of answering
    "would run". Stage 5's runs used `force_train=true` (or an up-to-date
    lock), so they never hit this.
- **This branch makes it more likely:** a new `src/log_anomaly/api/` also
  changes that dependency. API-only changes would mark the model out of date.
- **Proposed fix (not in this branch):**
  - narrow the train stage's code dependencies to what the model uses;
  - decide run or skip from `dvc status` (a modified dependency runs; a
    missing data file that's in the remote doesn't);
  - don't retry this deterministic error;
  - refresh `dvc.lock`.

**A model trained on Windows doesn't load on Linux, as MLflow stores it.**
- **Why:** v1's MLmodel records the absolute Windows path its code was saved
  from (`model_code_path: C:\...\pyfunc_model.py`). MLflow loads
  `basename(path)`, and on Linux `basename()` doesn't split a Windows path. v6,
  trained in Airflow (Linux), has a POSIX path.
- **The API's fix:** it rewrites that one field, in its downloaded copy only,
  to the file's name and logs that it did. The registry and the model's files
  are untouched. Tested, and v1 serves.
- **The root cause stays:** training should not record an absolute path.
  Training in Airflow (Linux) avoids it.

## Files

- `01-up-ready-info.txt`: startup timing, `/health/ready`, `/info` (v1).
- `02-replay-v1.txt`: the 2,000-block replay with the parity check, and the
  20,000-block replay.
- `03-switch-to-v6.txt`: the switch, `/info` (v6), the replay, the v1 vs v6
  comparison.
- `04-bad-pin.txt`: `MODEL_VERSION=999`, then back to 1.
- `05-request-and-metrics.txt`: a 2-line `k8s_live` request with its
  response and headers, two prediction-log lines, and the `/metrics` excerpt.
- `06-image-memory-trivy.txt`: image size and layers, `docker stats`, the
  Trivy summary, the slim-install check in the image.
- `07-installs.txt`: every install, checked.
- `08-found-train-dry-run.txt`: the failing pipeline run on `main`.
- `commands.txt`: how each check was run.
