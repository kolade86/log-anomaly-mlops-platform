# Log Anomaly Detection on an Open-Source MLOps Platform

A production-style, open-source MLOps platform on Kubernetes (EKS), with log
anomaly detection as its workload: Loghub HDFS logs, parsed with Drain3 and
scored with an Isolation Forest. The model is deliberately simple. The work is
in the platform around it: versioned data, an orchestrated and gated training
pipeline, a model registry with human promotion, GitOps canary releases,
rollback, and monitoring against SLOs.

## Status

| # | Stage | Status |
|---|---|---|
| 0 | Sandbox capability check; repo, Python env, pre-commit, CI skeleton | done ([evidence](docs/results/2026-12-07-sandbox-probe/)) |
| 1 | HDFS data + DVC; train / held-out / CT-slice split | done ([evidence](docs/results/2026-12-10-stage1-data/)) |
| 2 | Parser (Drain3) + features, shared by training and serving | done ([evidence](docs/results/2026-12-10-stage2-parser-features/)) |
| 3 | Training + evaluation + MLflow tracking | done ([evidence](docs/results/2026-12-10-stage3-training/)) |
| 4 | Gate + registry (aliases) + lineage tags | done ([evidence](docs/results/2026-12-10-stage4-gates-registry/)) |
| 5 | Airflow DAG | done ([evidence](docs/results/2026-12-10-stage5-airflow/); run-or-skip fix: [evidence](docs/results/2026-12-10-pipeline-run-or-skip/)) |
| 6 | FastAPI `/detect`, `/health`, `/metrics` | done ([evidence](docs/results/2026-12-10-stage6-api/)) |
| 7 | Monitoring locally: Prometheus, Grafana, Evidently | done ([evidence](docs/results/2026-12-10-stage7-monitoring/)) |
| 8 | Local Kubernetes rehearsal: Argo CD, Helm for MLflow and Airflow | done ([evidence](docs/results/2026-12-11-stage8-kind-gitops/)) |
| 9 | Terraform AWS layer (one root, applied locally) + Argo CD bootstrap; images pushed through GitHub OIDC; Pod Identity, Secrets Manager + ESO | in progress ([runbook](docs/runbook-eks.md), [sandbox trade-offs](docs/sandbox-tradeoffs.md)) |
| 10 | Security hardening (ESO and Pod Identity moved into stage 9) | planned |
| 11 | App CD: image deployed by digest | planned |
| 12 | Model CD: promotion PR, Argo Rollouts canary, rollback | done on kind ([results](docs/results/2026-12-13-stage12-kind/README.md)); on EKS the canary splits by replica count (no load balancer) |
| 13 | Live traffic: HDFS replay + Kubernetes log shipping | planned |
| 14 | Continuous training demo | planned |
| 15 | Reliability: SLOs, burn-rate alert, HPA, load test | done on kind ([evidence](docs/results/2026-12-19-stage15-kind/README.md)); a tested backup restore is a production next step |
| 16 | README, docs and dated evidence | planned |

## Planned stack

Terraform · EKS · RDS PostgreSQL · S3 · ECR · DVC · SeaweedFS (local S3) · Drain3 · Airflow · MLflow ·
FastAPI · GitHub Actions · Argo CD · Argo Rollouts · External Secrets Operator ·
Prometheus · Grafana · Alertmanager · Evidently

## Run it locally

Needs Docker Desktop and Python 3.12. From the repo root (Git Bash on Windows):

```bash
cp .env.example .env               # then replace each change-me with a random value:
                                   # python -c "import secrets; print(secrets.token_hex(20))"
                                   # (AIRFLOW_FERNET_KEY needs a Fernet key: see the file)
docker compose up -d --wait        # SeaweedFS (127.0.0.1:8333), Postgres, MLflow (127.0.0.1:5000),
                                   # Airflow (127.0.0.1:8080), the API (127.0.0.1:8000), and
                                   # monitoring: Prometheus (:9090), Alertmanager (:9093),
                                   # Grafana (:3000), the monitor (:8090); the first run
                                   # builds four images
scripts/create_bucket.sh           # creates the "dvc", "mlflow" and "capture" buckets; safe to repeat

python -m venv .venv && source .venv/Scripts/activate   # bin/activate on Linux/macOS
pip install -e ".[train,serve]" -r requirements-dev.txt   # everything, for development
pip install --no-deps -r requirements-fit.txt   # Drain3, for fitting the parser (see the file)

set -a; . ./.env; set +a           # DVC's credentials go in .dvc/config.local (gitignored)
dvc remote modify --local objectstore access_key_id "$OBJECTSTORE_ACCESS_KEY"
dvc remote modify --local objectstore secret_access_key "$OBJECTSTORE_SECRET_KEY"

# Optional: hardlink the data to DVC's cache instead of keeping a second copy
# (saves about 3 GB). DVC then makes the data files read-only.
dvc config --local cache.type hardlink,copy
```

Then either pull the versioned data from the object store, or, on a fresh store,
download it from Zenodo and rebuild the pipeline:

```bash
dvc pull                                  # the raw data and every stage's outputs, byte-identical

python -m log_anomaly.data.download       # or: download, verify against config/dataset-manifest.json
dvc add data/raw && dvc repro            #     re-track the raw data, rebuild every stage,
dvc push                                  #     and store it all in the object store
```

The split is by time, by block: blocks are ordered by when they first appear
and cut 60 / 25 / 15 into train, held-out (replayed through the API later) and
CT (published later as a new data version). See `params.yaml` and
`data/splits/summary.json`.

### Pipeline so far

```
data/raw.dvc ──► split ──► parse ──► features ──► train
                   └──────────────────►┘
```

- **split:** HDFS.log → train / held-out / CT by time, by block (`data/splits/`).
- **parse:** Drain3 learns log templates from **train only** and freezes them
  (`artifacts/parser/`). Matching never adds a template; a line that fits none
  counts as `unknown`.
- **features:** one row per block, a count per template plus `unknown` and
  `n_lines` (`data/features/*.parquet`). Training and the API use the same
  function.

- **train:** an Isolation Forest on the template counts, evaluated and logged
  to MLflow (`artifacts/model/`, `artifacts/train_metrics.json`).

`dvc repro` reruns only the stages whose code, parameters or inputs changed;
`dvc dag` draws the graph.

### Training and MLflow

The MLflow UI is at **http://127.0.0.1:5000**. With `MLFLOW_TRACKING_URI` set
(it is in `.env`), every `train` run is logged to the `log-anomaly` experiment;
without it, training still writes its local outputs and skips MLflow.

```bash
set -a; . ./.env; set +a           # exports MLFLOW_TRACKING_URI=http://127.0.0.1:5000
dvc repro                          # runs only what changed; `train` logs one MLflow run
python scripts/sweep.py --out runs.csv   # 12 tracked runs over a small grid
```

Each run records its parameters, metrics, lineage tags (Git commit, DVC hashes
of the features and the parser, parser version, feature columns, threshold) and
the model. The model is an MLflow pyfunc that packages its own preprocessing:
raw log lines in, one score per block out. It contains **no pickle**: the
wrapper is logged as *models from code* (`log_anomaly/pyfunc_model.py`), and
the Isolation Forest is a skops file, loaded with an explicit list of trusted
types.

For one-off runs, `--set` overrides a train param without touching
`params.yaml` (for example `python -m log_anomaly.training.train --set
n_estimators=5 --run-name weak --model-out <dir>/model ...`; see the module
docstring).

**Local MLflow has no authentication.** It listens on 127.0.0.1 only, and its
artifacts are proxied by the server, so clients never hold storage
credentials. The EKS deployment (stage 9 onward) is different: it won't be
reachable without access controls.

**Evaluation design.**

- The model is fitted on the first 90% of train blocks by time, **without labels**.
- The **threshold** is the score quantile on the last 10% of train blocks
  (validation) that flags the target alert rate (`train.alert_rate`), moved up
  to the midpoint before the next distinct validation score: the same blocks
  are flagged, but no block scores exactly the threshold, so a last-bit
  rounding difference between CPUs can't flip a verdict (stage 13). It uses no
  labels either.
- **Held-out is the fixed benchmark.** Every model version is scored on the
  same held-out blocks, so a challenger and the champion are always compared on
  identical data.
- Labels are used only to evaluate.

### Model lifecycle so far

```
train run ──► gates ──► registered vN, alias challenger ──► person: promote.py ──► alias champion
              └─ any gate fails: no version, exit 1
```

```bash
set -a; . ./.env; set +a
python -m log_anomaly.registry.register --latest-train   # or --run-id <id>
python scripts/promote.py --version N                    # side by side with the champion, then y/N
python scripts/promote.py --rollback                     # champion back to previous_champion
```

The gates (settings in `params.yaml`, under `gate:`):

| Gate | Passes when |
|---|---|
| quality | held-out F1 ≥ 0.50 **and** held-out FPR ≤ 1% (to keep alert fatigue down) |
| champion | no champion yet, or F1 ≥ champion F1 + 0.0 (a tie passes), on the same benchmark: the logged metrics if both runs used the same held-out features and parser, otherwise the champion is re-scored on the current held-out lines with its own model |
| reproducibility | trained from a committed tree (`git_dirty` false, `git_sha` known) |
| lineage | commit, DVC hashes of the train and held-out features and of the parser, parser version, feature-columns hash and threshold are all tagged |

The registered model is `log-anomaly-detector`. Each version carries the
lineage and gate results as tags. Only aliases are used (`challenger`,
`champion`); registry stages are deprecated. Registering a run twice does
nothing the second time. Each run gets its gate report as an artifact
(`gates/gate_report.json`) and `gate_*` tags.

`promote.py` is promotion on the local Compose stack. On kind and EKS (stage 12),
promotion is a PR that pins the version (`scripts/propose_model.sh N`), then an Argo
Rollouts canary with an analysis on Prometheus; the reconcile CronJob moves `champion`
only once the rollout is complete ([runbook-eks.md](docs/runbook-eks.md), "Model
release").

### How the pipeline runs (Airflow)

The DAG `log_anomaly_training` runs the whole lifecycle from **committed code**:

```
resolve_ref → check_already_done → split → parse → features → train → register → summary
```

- **Airflow clones a commit.** Each task clones the public repo at the commit
  `resolve_ref` pinned (from the `git_ref` param) into a fresh workspace, and
  deletes it when the task ends. It never uses your working folder, so every
  run has a real, pushed `git_sha`. Push before you trigger.
- **One DVC stage per task.** `dvc.yaml` still defines the commands. A task
  pulls only its stage's inputs from the object store, runs the stage, pushes
  its outputs, and hands the updated `dvc.lock` to the next task. Whether a
  stage runs is decided before anything is downloaded, from `dvc status` and
  `dvc.lock`: a changed code or params dependency, a changed command, or an
  input an upstream stage just changed makes it run; otherwise it's skipped.
  The run's log lists the reasons. Tasks share no filesystem, so on Kubernetes
  each runs in its own pod (see [Run on local Kubernetes](#run-on-local-kubernetes)).
- **The train stage depends only on the code the model ships** (patterns,
  parsing, features, the pyfunc wrapper), the packaging and the training code;
  changing the API, registry or orchestration code retrains nothing.
- **Gates, then the registry.** `register` gates and registers the exact MLflow
  run this DAG run trained. **A rejection isn't a failure:** registered,
  rejected and already registered all end the task successfully. The run is
  tagged `pipeline_key`, `airflow_dag_run_id` and `git_ref`, and the final
  `dvc.lock` is logged with it.
- **One run at a time** (`max_active_runs=1`; `train` holds the single slot of
  the `training` pool). Clone, DVC and MLflow steps retry twice with backoff;
  the gates never retry, and neither does a failure retrying can't fix (DVC
  can't decide whether a stage must run): that task fails at once.
- **Idempotent.** The key is the commit + the data (`data/raw.dvc`,
  `data/ct.dvc`) and params hashes + `force_train`. The training run carries
  the key from the moment it is created. If MLflow already has a registered or rejected run for the key,
  the run stops after `check_already_done` ("already processed"). If train is
  retried, the run an earlier try logged is marked FAILED and `superseded`.

The Airflow UI is at **http://127.0.0.1:8080** (user `admin`, password
`AIRFLOW_ADMIN_PASSWORD` from `.env`). Trigger from the UI (**Trigger** with
params), or from the CLI:

```bash
docker compose exec airflow-scheduler airflow dags trigger log_anomaly_training \
  -c '{"git_ref": "main", "force_train": false}'
```

`git_ref` is a branch, tag or commit SHA; `force_train` runs the train stage
even if DVC says it's up to date. Each run's summary line is its note in the UI.

**Continuous training (Compose):** the DAG also runs every 15 minutes on
`PIPELINE_GIT_REF` (`.env`, default `main`); an unchanged commit skips. To publish
the CT slice as new data: `cp data/splits/ct.log data/ct/ && dvc add data/ct &&
dvc push`, then commit and push `data/ct.dvc`. The next run trains on train + CT
and registers a challenger tagged `dvc_md5_data_ct` (if it passes the gates).

## Inference API

The API (`src/log_anomaly/api/`, image `docker/api/Dockerfile`) serves **one
pinned model version** from the registry at **http://127.0.0.1:8000**. Every
response names the version that answered it.

```bash
curl -s -X POST http://127.0.0.1:8000/detect -H "Content-Type: application/json" -d '{
  "source": "hdfs_replay",
  "groups": [{"id": "blk_-1608999687919862906", "lines": [
    "081109 203518 143 INFO dfs.DataNode$DataXceiver: Receiving block blk_-1608999687919862906 src: /10.250.19.102:54106 dest: /10.250.19.102:50010",
    "081109 203519 145 INFO dfs.DataNode$PacketResponder: PacketResponder 2 for block blk_-1608999687919862906 terminating"]}]}'
# {"model_name":"log-anomaly-detector","model_version":"1","request_id":"...",
#  "groups":[{"id":"blk_-1608999687919862906","score":0.714,"is_anomaly":true,"unknown_lines":0,"n_lines":2}]}
# (a block cut down to two lines looks unusual; whole blocks are what the model expects)
```

| Endpoint | What it returns |
|---|---|
| `POST /detect` | a score per group: `score` (higher is more anomalous), `is_anomaly`, `unknown_lines` (lines no template matches), `n_lines`; header `X-Model-Version`. 503 until ready |
| `GET /health/live` | 200 while the process is up |
| `GET /health/ready` | 200 only once the assigned version is loaded and checked; otherwise 503 with the reason |
| `GET /info` | the app version and Git commit, and the loaded model: version, run ID, parser version, threshold, load time |
| `GET /metrics` | Prometheus metrics, labelled by model version and traffic source (never by group ID) |

- **A request** carries `source` (`hdfs_replay` or `k8s_live`) and groups of
  raw lines. Each group is scored as one unit: an HDFS block, or later a time
  window of Kubernetes logs. Limits (groups, lines, line length, body size)
  return 413 or 422; they're settings (`MAX_GROUPS`, `MAX_LINES`,
  `MAX_LINE_LENGTH`, `MAX_BODY_BYTES`).
- **The version is pinned:** `MODEL_VERSION` (required, a number; aliases and
  "latest" are refused) and `MODEL_NAME`. Locally it's in `.env`; from stage 12
  it's pinned in Git. A new model needs no new image: change the pin and
  restart (`docker compose up -d api`).
- **Ready means checked.** At startup the API resolves `models:/<name>/<version>`,
  checks that the version's run passed the gates (`gate_result=pass`), checks
  that the model's bundled scoring code is the code in the image, loads it with
  pickle loading off, and runs a warm-up prediction on the model's own input
  example. Any failure keeps it at 503 with the reason (in the body and the
  logs), and the process keeps running.
- A change to the parser/feature (scoring) code is a model change: it needs a
  retrain and a new registered version before an image with that code can
  serve it (enforced by the readiness code check).
- **Models are portable.** A model records its code file by name and bundles
  only the scoring code, so one trained on Windows loads on Linux as is. Older
  versions (v1, trained on Windows before this fix) record an absolute Windows
  path: the API reads it as the file name and logs a warning.
- **Each prediction is logged** as one JSON line (request ID, group ID, score,
  outcome, unknown lines, model version, source), never with the raw lines.
- **The image is slim:** it installs only `.[serve]` (FastAPI, uvicorn,
  prometheus-client, pydantic-settings, mlflow-skinny, boto3 for capture, plus the core: pandas,
  scikit-learn, skops). No Drain3, DVC, Airflow or full MLflow. It runs as a
  non-root user with a read-only root filesystem.

Replay held-out blocks through it and measure it live (latency, and precision,
recall and F1 against the labels):

```bash
python scripts/replay.py --blocks 2000                   # results in .replay/
python scripts/replay.py --blocks 200 --compare-model artifacts/model   # parity check too
```

Incident simulations (each says SIMULATION in its output):

```bash
python scripts/replay.py --only-anomalies --blocks 300        # an anomaly-rate spike
python scripts/replay.py --corrupt-rate 0.3 --blocks 5000     # lines no template knows
python scripts/replay.py --source k8s_live --synthetic 500    # Kubernetes-style lines,
                                                              # in one-minute groups
python scripts/replay.py --port 8001                          # the api-v7 preview (below)
```

## Monitoring

Service health, data quality, drift and live model quality, **per model
version**, all locally in Docker Compose:

| What | Where |
|---|---|
| Grafana: dashboards "Log anomaly: Service" and "Log anomaly: Model" (provisioned from `monitoring/grafana/`, user `admin`, password `GRAFANA_ADMIN_PASSWORD` in `.env`) | http://127.0.0.1:3000 |
| Prometheus (recording and alert rules in `monitoring/prometheus/rules/`) | http://127.0.0.1:9090 |
| Alertmanager (sends every alert to the monitor's webhook) | http://127.0.0.1:9093 |
| The monitor: `/metrics`, `/status` (the last cycle), `/alerts` (deliveries received) | http://127.0.0.1:8090 |
| SLOs: availability 99.5%, p95 under 250 ms for requests of 50 groups or fewer | [docs/slo.md](docs/slo.md) |

**How it works:**

- **Prediction capture.** The API writes one record per scored group to the
  `capture` bucket, as hourly-partitioned JSON Lines
  (`source=<source>/date=<d>/hour=<h>/`): the prediction, the model version and
  the group's feature vector (its template counts). **Never the raw lines.**
  It never slows down or breaks serving: requests only fill a bounded buffer,
  and a background thread parses and writes, using at most a quarter of the
  CPU. When it can't keep up, or the object store is down, it drops and counts
  (`log_anomaly_capture_dropped_total`). `CAPTURE_ENABLED=false` turns it off.
- **The monitor** (its own service and image) reads the last 15 minutes of
  capture every minute and computes:
  - **data quality** per source: the unknown-line rate, empty, oversized and
    incomplete groups;
  - **drift** with **Evidently**: each feature's PSI against a sample of the
    **training features of the version being served** (found from its run's
    lineage tag, read straight from the DVC remote), the share of drifted
    features and the top ones;
  - **live quality** per version: precision, recall, F1 and FPR against the
    labels (`blocks.csv`, standing in for ground truth that arrives later),
    and the ratio to the version's benchmark (held-out) F1.

  Below a minimum sample (drift: 500 groups; quality: 1,000 groups with 20
  anomalies) it reports **insufficient data**, never 0. Evidently doesn't run
  on pandas 3 yet, so the monitor image has its own dependencies
  (`requirements-monitor.txt`, pandas 2.3). It never runs scoring code.
- **Two sources, kept apart.** `hdfs_replay` (labelled held-out HDFS) measures
  the model. `k8s_live` (unlabelled Kubernetes logs) measures only the
  integration: volume and unknown-line rate, on its own dashboard row. It
  **never** enters drift or quality: the model was trained on HDFS, so those
  numbers would mean nothing for it.

**Alerts** (thresholds in one place: `monitoring/prometheus/rules/thresholds.yml`;
unit-tested with `promtool test rules`):

| Alert | Fires when | Severity |
|---|---|---|
| `ApiDown` | an API can't be scraped for 1 min | critical |
| `ApiNotReady` | an API is up but its model isn't ready for 2 min | critical |
| `HighErrorRate` | over 5% of `/detect` requests are 5xx over 5 min | critical |
| `LatencySLOBreach` | p95 of `/detect` (≤ 50 groups) is over 250 ms for 5 min | warning |
| `UnknownLineRateHigh` | over 5% of `hdfs_replay` lines are unknown over 5 min | warning |
| `FeatureDriftDetected` | over 20% of features drifted, with enough data, for 2 min | warning |
| `LiveQualityDegraded` | live F1 below 0.8 × the benchmark F1, with enough data, for 5 min | critical |
| `CaptureFailing` | capture dropped records in the last 5 min | warning |
| `MonitorStale` | no good monitor cycle for 5 min, or the monitor is down | warning |

The drift threshold sits above what clean held-out traffic already shows: the
held-out period differs from the training period, and 13-15% of features
(6-7 of 46) drift with no incident at all.

**Per-version views (a canary preview).** A second API pinned to v7 runs only
when asked; the dashboards then show both versions side by side:

```bash
docker compose --profile compare up -d --wait api-v7   # on 127.0.0.1:8001
python scripts/replay.py --blocks 5000 --port 8001
docker compose --profile compare stop api-v7
```

## Run on local Kubernetes

A rehearsal of EKS on [kind](https://kind.sigs.k8s.io/): the whole platform runs in a
local cluster, **installed from Git by Argo CD**. Only the object store and Postgres stay
in compose, standing in for S3 and RDS. Needs kind, kubectl and Helm.

```bash
scripts/kind_up.sh --wait          # compose objectstore + postgres, the cluster, our images,
                                   # Argo CD, the Secrets (.env), the add-ons, then the Applications;
                                   # waits until every Application is Synced and Healthy
                                   # (about 11 min from scratch, 7 of them loading images)
scripts/kind_ports.sh              # port-forwards the UIs to 127.0.0.1 (Ctrl-C stops them;
                                   # re-run it after a rollout replaces a pod it forwards to)
scripts/kind_down.sh               # deletes the cluster only; the registry, runs and data stay
                                   # in compose's Postgres and object store
```

`TARGET_REVISION=<branch>` makes Argo CD follow a branch instead of `main`.

| UI | Address | Login |
|---|---|---|
| Argo CD | http://127.0.0.1:8081 | admin / `scripts/kind_ports.sh --argocd-password` |
| MLflow | http://127.0.0.1:5000 | |
| Airflow | http://127.0.0.1:8080 | admin / `AIRFLOW_ADMIN_PASSWORD` |
| Grafana | http://127.0.0.1:3000 | admin / `GRAFANA_ADMIN_PASSWORD` |
| Prometheus | http://127.0.0.1:9090 | |
| API, monitor | http://127.0.0.1:8000, :8090 | |

- **Nodes sized like EKS t3.medium.** 1 control plane, 4 `platform` workers and 1
  `training` worker (tainted: only the training tasks go there). Each worker's kubelet
  reserves the rest of the laptop, leaving a t3.medium's allocatable (3,309 Mi, 1.93
  CPU), so a pod that wouldn't fit on EKS stays Pending here too.
  ([deploy/kind/gen_config.py](deploy/kind/gen_config.py))
- **GitOps: Argo CD deploys what CI builds; the bootstrap installs everything else.**
  `kind_up.sh` (Terraform on EKS) installs, with Helm: Argo CD, `platform-base` (the
  namespaces, priority classes and external services), metrics-server, a lean
  kube-prometheus-stack and Argo Rollouts (charts pinned once, in
  [deploy/addons.yaml](deploy/addons.yaml)), then three Argo CD Applications
  ([deploy/argocd/applications/](deploy/argocd/applications/)). Argo CD keeps those as
  Git says (prune, self-heal): `log-anomaly`
  ([deploy/charts/log-anomaly/](deploy/charts/log-anomaly/): the API pinned to a model
  version, the monitor, their ServiceMonitors, plus our rules and dashboards), `mlflow`
  ([our chart](deploy/charts/mlflow/), 2 workers, no job runner) and `airflow` (the
  official chart, KubernetesExecutor). Every chart and third-party image is pinned (images
  by digest).
- **No secrets in Git.** `kind_up.sh` creates the Kubernetes Secrets from `.env`, and gives
  the Applications the repo URL (on EKS: Secrets Manager and External Secrets).
- **The external services** are `postgres.external` and `objectstore.external`
  (ExternalName Services); the compose containers join kind's Docker network.
- **Our images** are built from the commit that last changed an image input and loaded
  into the nodes (`scripts/kind_images.sh build | pin | load`); the values files pin
  that tag, so Git says exactly what runs.
- **Training tasks run as pods on the training node**, from a slim **pipeline** image
  (1.6 GB, against 3.3 GB for the Airflow image): a minimal Airflow, the same version as
  the scheduler's (one `AIRFLOW_VERSION` in
  [docker/airflow/Dockerfile](docker/airflow/Dockerfile) builds both), plus the
  pipeline's virtualenv. Finished task pods are kept, so `kubectl logs` shows a task's
  output.
- **The budget is checked.** `scripts/check_budget.py --rendered` (in the tests workflow) renders every
  chart and fails on a pod without requests and limits, a pod larger than a node, or a
  pool whose requests exceed its nodes; `--live` does the same for the running cluster.

**The budget** (t3.medium: 3,309 Mi and 1,930 m allocatable per node), as rendered by
`check_budget.py`, with one training task running:

| Pool | Nodes | Memory requested | CPU requested | Memory headroom |
|---|---|---|---|---|
| platform | 4 | 4,864 Mi of 13,236 Mi (37%) | 1,460 m of 7,720 m | 8,372 Mi |
| training | 1 | 1,048 Mi of 3,309 Mi (32%) | 510 m of 1,930 m | 2,261 Mi |

## Cleaning up

```bash
scripts/clean_local.sh --dry-run   # list what the project stores, with sizes
scripts/clean_local.sh             # delete what dvc pull or the download can restore,
                                   # Airflow's logs and leftover workspaces (.airflow),
                                   # and the replay results (.replay)
scripts/clean_local.sh --all       # also delete the kind cluster, the Docker volumes (DVC
                                   # data and capture; MLflow and Airflow databases;
                                   # Prometheus, Alertmanager and Grafana) and images (every
                                   # log-anomaly/* image and tag, the kind node image): the
                                   # data must then be downloaded again
```

## CI/CD

Five GitHub workflows ([the details](docs/runbook-eks.md#the-workflows)). Every action
pinned by commit SHA, least-privilege permissions per job, no stored secrets: AWS
through OIDC, the account and region from repository variables.

| Workflow | Runs on | Does |
|---|---|---|
| `tests` | pushes to any branch but main; pull requests | pytest and pre-commit; chart render, resource budget, promtool, amtool, dashboards; script modes, shellcheck, actionlint. Each job only when its own files changed |
| `terraform-checks` | pull requests changing `terraform/` | fmt, validate, tflint, `terraform test` |
| `terraform-plan` | pull requests changing `terraform/`; manual | `terraform plan` against the sandbox (skipped without one) |
| `terraform-apply` | manual only, with a typed confirmation and an approval | apply or destroy: how a team would run it. **Here Terraform is applied locally** ([runbook](docs/runbook-eks.md)) |
| `images` | pull requests and pushes to main changing an image input; manual | per image: hadolint, build, checks, Trivy, Syft SBOM; on main: push to ECR, Cosign keyless signature, the SBOM attached in ECR (ORAS, an OCI referrer) and its sha256 attested, then the new tag committed to the EKS values files, which Argo CD deploys |

On EKS, Alertmanager also sends every alert to an SNS topic that mails you, with the
severity first in the subject.

## Docs

- [Design](docs/design.md)
- [SLOs](docs/slo.md)
- [Runbook: the platform on EKS](docs/runbook-eks.md)
- [Sandbox trade-offs: what the sandbox forces, and what production would do](docs/sandbox-tradeoffs.md)
- [Results and evidence](docs/results/)

## Dataset credit

HDFS_v1 from [Loghub](https://github.com/logpai/loghub): Jieming Zhu, Shilin He,
Pinjia He, Jinyang Liu, Michael R. Lyu, *Loghub: A Large Collection of System
Log Datasets for AI-driven Log Analytics*, ISSRE 2023. Downloaded from
[Zenodo record 8196385](https://zenodo.org/records/8196385) (CC BY 4.0).
