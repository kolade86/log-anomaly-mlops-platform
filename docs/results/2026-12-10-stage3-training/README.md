# Stage 3: Isolation Forest training, tracked in self-hosted MLflow (10 Dec 2026)

## What was proved

1. **Self-hosted MLflow runs locally.** Docker Compose runs SeaweedFS, Postgres
   18.7 (MLflow's own role and database; no host port) and MLflow 3.18.1
   (`127.0.0.1:5000`). The server proxies artifacts to the `mlflow` bucket, so
   training never holds storage credentials. All three services are healthy.
2. **`dvc repro` trains and tracks.** The `train` stage fits the model, writes
   `artifacts/model` (MLflow format) and `train_metrics.json`, and logs a run
   to the `log-anomaly` experiment: 10 params, 30 metrics, lineage tags (Git
   commit, DVC hashes of the train/held-out features and the parser, parser
   version, feature columns, threshold), the parser files, a score plot and
   the model.
3. **The model packages its preprocessing.** The logged pyfunc takes raw log
   lines and returns one score per block, reusing the stage 2 parser and
   feature code (shipped inside the model). Loaded by its run URI **in a fresh
   process, with the repo's `src/` removed from the path**, it imported its own
   bundled code and scored 3 held-out blocks exactly as `artifacts/model` and
   the direct pipeline did (`fresh-process.txt`).
4. **Deterministic.** `dvc repro --force` of `train` gave an identical
   `train_metrics.json` and identical scores for all 143,765 held-out blocks.
5. **A tracked sweep.** 12 runs over `n_estimators` × `max_samples` ×
   `alert_rate`, exported with `mlflow.search_runs` (`runs.csv`).
6. **The refactor changed nothing.** The block-ID rule moved to
   `log_anomaly/patterns.py`, so the parser no longer imports the split code.
   `dvc repro` re-ran split, parse and features: all 10 deterministic outputs
   kept their hashes; only the two timing files changed.

## The DVC `train` run

Defaults: 200 trees, `max_samples` 256, `alert_rate` 0.03, `random_state` 42.
Fitted on 310,532 blocks in 0.8 s.

| | Validation (34,504 blocks) | Held-out (143,765 blocks) |
|---|---:|---:|
| Precision | 0.508 | **0.933** |
| Recall | 0.556 | 0.376 |
| F1 | 0.531 | **0.536** |
| False-positive rate | 0.93% | 0.09% |
| Alert rate (target 3%) | 1.85% | 1.28% |
| ROC-AUC | 0.942 | **0.979** |
| Average precision (PR-AUC) | 0.336 | 0.754 |

Threshold: 0.6893 (score = −`score_samples`, higher = more anomalous).

- The actual alert rate is below the 3% target. Many blocks have identical
  feature vectors and therefore identical scores; a block is flagged only when
  its score is strictly above the threshold, so a tied group is never split.
- ROC-AUC is high, so the ranking is good. F1 is limited by the threshold: it
  is chosen without labels, at a fixed alert rate. The sweep shows the effect.

## Sweep (12 runs, ranked by held-out F1)

| Run | Trees | max_samples | alert_rate | Val F1 | Held-out F1 | Precision | Recall | ROC-AUC |
|---|---:|---:|---:|---:|---:|---:|---:|---:|
| sweep-09 | 300 | 256 | 0.05 | 0.434 | **0.704** | 0.816 | 0.619 | 0.979 |
| sweep-12 | 300 | 1024 | 0.05 | 0.428 | 0.692 | 0.813 | 0.602 | 0.902 |
| sweep-06 | 100 | 1024 | 0.05 | 0.428 | 0.692 | 0.813 | 0.602 | 0.902 |
| sweep-03 | 100 | 256 | 0.05 | 0.393 | 0.680 | 0.809 | 0.586 | 0.979 |
| … | | | | | | | | |
| sweep-04 | 100 | 1024 | 0.02 | 0.048 | 0.218 | 0.821 | 0.126 | 0.902 |

All 12 rows: `runs.csv`. What it shows:

- A higher alert rate (0.05) roughly doubles recall for a small loss of precision.
- `max_samples` 256 ranks better than 1024 (ROC-AUC 0.979 vs 0.902).
- Alert rates 0.02 and 0.03 often give the same threshold (ties again).
- **Validation and held-out disagree on the best run.** Validation F1 favours
  0.03, held-out favours 0.05. Held-out is the fixed benchmark, so it isn't
  used to pick hyperparameters (that would tune on the benchmark); stage 4's
  gate compares models on it.

## Sizes added by this stage

| What | Size |
|---|---:|
| Image `ghcr.io/mlflow/mlflow:v3.18.1` | 970 MB |
| Image `log-anomaly/mlflow:3.18.1` (built on it, shared layers) | 1.01 GB (about 40 MB extra) |
| Image `postgres:18.7-alpine` | 316 MB |
| Volume `log-anomaly_postgres-data` | 70 MB |
| Bucket `mlflow` (14 runs, 2 models) | 4.1 MB |
| `artifacts/model` | 1.3 MB |
| `.venv` (MLflow, scikit-learn, matplotlib) | 241 MB → 871 MB |

## Files

- `train_metrics.json`: the DVC `train` run's metrics (deterministic; no timings).
- `runs.csv`: the 12 sweep runs.
- `fresh-process.txt`: the fresh-process load and the score comparison.
- `commands.txt`: commands and trimmed output.
- `dvc-dag.txt`: the pipeline graph.
- [`mlflow-runs.png`](mlflow-runs.png): the MLflow runs list (12 sweep runs and 2 `train` runs, sorted by held-out F1).
- [`mlflow-run.png`](mlflow-run.png): one `train` run's metrics, parameters and lineage tags.
