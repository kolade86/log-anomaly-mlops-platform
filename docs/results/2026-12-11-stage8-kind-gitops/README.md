# Stage 8: local Kubernetes rehearsal (kind + Argo CD + Helm)

Date: 11 Dec 2026. Branch `feat/stage8-kind-gitops`. Text evidence only; every output
here is trimmed, with local paths and names removed.

The whole platform runs on a local kind cluster, **installed from Git by Argo CD**,
with each worker sized like an EKS t3.medium. Only the object store and Postgres run in
compose (standing in for S3 and RDS). No AWS calls were made. No model was promoted:
`champion` stayed v6 throughout.

## The cluster

| | |
|---|---|
| Kubernetes | kind v0.33.0, node image `kindest/node:v1.37.0` (pinned by digest) |
| Nodes | 1 control plane; 4 `pool=platform` workers; 1 `pool=training` worker, tainted `pool=training:NoSchedule` |
| t3.medium emulation | the kubelet's `systemReserved` leaves **3,309 Mi and 1,930 m allocatable** per node (a t3.medium's); the kubepods cgroup is capped there, so a pod that doesn't fit stays Pending, as on EKS |
| External services | `postgres.external` and `objectstore.external` (ExternalName Services) resolve to the compose containers, which join kind's Docker network |
| GitOps | `kind_up.sh` installs only Argo CD (chart 10.20.9) and one root Application; Argo CD installs the rest in sync waves, with prune and self-heal |
| Charts (pinned) | argo-rollouts 2.43.12, metrics-server 3.14.0, kube-prometheus-stack 96.2.0, airflow 1.22.0, ours: platform-base, mlflow, log-anomaly, monitoring |

## Checks

| # | Check | Expected | Observed |
|---|---|---|---|
| 1 | `kind_up.sh --wait` from scratch at `feat/stage8-kind-gitops` (`01`) | every Application Synced and Healthy | **670 s (11 min)**: cluster 52 s, loading our images into the nodes 428 s, Secrets and Argo CD 65 s, then Argo CD installed everything in **125 s**. All 9 Applications Synced/Healthy |
| 2 | MLflow UI on kind (`02`) | the existing experiments and registry | experiment `log-anomaly` (24 runs), v1-v7, `champion` 6, `challenger` 7: the same Postgres as compose |
| 3 | The API on kind (`02`) | v6, ready | `/health/ready` 200; `/info`: v6, run `a6b3d7fe`, loaded in 8.8 s |
| 4 | Replay 2,000 held-out blocks through the port-forward (`02`) | scored; parity | 2,000 blocks, p50 43 ms, p95 63 ms, p99 72 ms; F1 0.688. **Parity: 200 of 200 scores identical to `artifacts/model`** (max diff 0) |
| 5 | Self-heal: `kubectl delete deployment api` (`03`) | Argo CD recreates it | recreated in **2 s**, ready in 16 s |
| 6 | Self-heal: `kubectl scale deploy/api --replicas=3` (`03`) | reverted | back to 1 in **2 s** |
| 7 | A GitOps change: API replicas 1 -> 2 in the kind values (`04`) | applied with no kubectl | 2 ready pods **101 s** after the push (Argo CD polls every 60 s) |
| 8 | Pending: the monitor's request raised to 3500 Mi in Git (`05`) | Pending, "Insufficient memory" | **Pending**: "0/6 nodes are available: 2 node(s) had untolerated taint(s), 4 Insufficient memory"; reverted in Git: Running and Synced/Healthy in 71 s |
| 9 | `check_budget.py --live` (`07`, `13`) | within budget | OK; see the budget table below |
| 10 | The monitor's memory, before and after, on the same window (`06`) | lower | peak RSS **1,094 MiB -> 556 MiB (-49%)** on 65,249 records, identical drift and F1 numbers |
| 11 | The DAG with `force_train=true` (`08`) | every task a pod on the training node; a new challenger; v6 stays champion | **success, 73.1 s**: 8 task pods, all on `log-anomaly-worker5`; split, parse and features skipped as current, train forced; **v8 registered as `challenger`**; `champion` still 6 |
| 12 | The same trigger again (`08`) | already processed | **success, 16.4 s**: "already processed: registered (run b1f6c27d)", split -> register skipped |
| 13 | Prometheus on kind (`09`) | API and monitor targets up; stage 7 rules loaded | `api` 2/2 up, `monitor` up; our 5 rule groups (24 rules) health ok; only Watchdog firing |
| 14 | Corruption (a simulation): 12,000 blocks at 30% corrupted lines, then 25,000 clean (`10`, `12`) | UnknownLineRateHigh fires, is delivered, resolves | pending 14:35:47, **firing 14:37:50**, delivered 14:37:51; **resolved 14:43:48** (delivered 14:43:51). FeatureDriftDetected also fired (14:38:31) and resolved when the corrupted records left the 15-minute window (14:55:21, drift share 0.130) |
| 15 | ApiDown: API replicas 0 in Git, then reverted (`11`, `12`) | fires, is delivered, resolves | pods gone 14:51:38, **firing 14:53:21**, delivered 14:53:22; reverted, 2 pods ready 14:55:51, **resolved 14:56:15** (delivered 14:56:22) |
| 16 | Tear down and rebuild: `kind_down.sh`, then `kind_up.sh --wait` (`13`) | Synced/Healthy again; the registry and runs still there | cluster deleted in 37 s (compose's objectstore and postgres kept running); rebuilt in **856 s (14 min 16 s)**: images 485 s, Argo CD 249 s after the root app. All 9 Applications Synced/Healthy. **Still there:** 25 MLflow runs, v1-v8, `champion` 6, `challenger` 8, all 17 Airflow DAG runs. The API served v6 again, 200 of 200 scores identical to `artifacts/model` |

## The pipeline on the KubernetesExecutor

Under Airflow 3 a task pod runs `python -m airflow.sdk.execution_time.execute_workload`:
the task SDK, which requires `apache-airflow-core`, and the DAG's `@task` comes from the
standard provider, which requires `apache-airflow`. So a task image can't avoid Airflow
core. The chosen design (option 1 of three that were put forward):

- **One Dockerfile, two images, one Airflow version.** `docker/airflow/Dockerfile` sets
  `ARG AIRFLOW_VERSION=3.4.0` once; target `airflow` (the scheduler, API server and DAG
  processor, and compose) is built `FROM apache/airflow:${AIRFLOW_VERSION}`, and target
  `pipeline` installs `apache-airflow==${AIRFLOW_VERSION}` from the same constraints
  file. `tests/test_kind_config.py` checks the chart's `airflowVersion` equals it.
- **The pipeline image** has a minimal Airflow (core, task SDK; the standard,
  cncf.kubernetes and postgres providers) and the pipeline's own virtualenv: **1.61 GB,
  against 3.32 GB** for the Airflow image. It runs as uid 50000 with a read-only root;
  only the workspace, `/tmp`, `/var/tmp` (DVC's site cache) and HOME are writable.
- **Every task runs on the training node** (`workers.kubernetes`: nodeSelector,
  toleration, priority class `log-anomaly-training`), requests 500 m / 1 Gi, limits
  1.5 CPU / 2.5 Gi. The DAG is a chain, so one task pod runs at a time.
- **Unchanged from stage 5:** a pushed commit is cloned per task, `dvc.lock` is handed
  over as an XCom, one DVC stage per task, idempotency by pipeline key. MLflow is
  `http://mlflow.mlflow:5000`; the connection and variables come from a Secret made by
  `kind_up.sh`.
- **Task logs:** finished task pods are kept (`delete_worker_pods = False`), so
  `kubectl logs` shows a task's output. Stage 9 sends task logs to S3 instead.

## Budget (t3.medium: 3,309 Mi and 1,930 m allocatable per node)

Requests, from `check_budget.py`; use, from `kubectl top pods` (summed per node), after
the rebuild (`13`):

| Pool (nodes) | Allocatable | Requested (live) | Requested (rendered, with one task pod) | Headroom (rendered) |
|---|---|---|---|---|
| platform (4) | 13,236 Mi, 7,720 m | 5,064 Mi (38%), 1,860 m | 4,864 Mi (37%), 1,460 m | 8,372 Mi |
| training (1) | 3,309 Mi, 1,930 m | 74 Mi (2%), 110 m (DaemonSets; no task running) | 1,048 Mi (32%), 510 m | 2,261 Mi |

The live platform figure is higher than the rendered one: the live check also counts the
kind-only pods the charts don't render (kindnet, kube-proxy, CoreDNS, local-path).

| Node | Pods' memory in use | Largest pods |
|---|---|---|
| control plane | 1,451 Mi (44%) | kube-apiserver 1,105 Mi |
| worker | 1,347 Mi (41%) | |
| worker2 | 1,130 Mi (34%) | |
| worker3 | 796 Mi (24%) | |
| worker4 | 528 Mi (16%) | |
| worker5 (training) | 56 Mi (2%) | task pods when the DAG runs |

The largest pods: MLflow 802 Mi (2 workers; request 768 Mi), Grafana 471 Mi, the Airflow
scheduler 426 Mi, the two API pods 271-274 Mi each, the Airflow DAG processor and API
server about 250 Mi each, the Argo CD controller 210 Mi, the monitor 187 Mi, Prometheus
166 Mi. Rendered in CI, `check_budget.py --rendered` takes about 13 s (Helm renders of
every chart).

## Images

| Image | Size | Notes |
|---|---|---|
| `log-anomaly/airflow` | 3.32 GB | the official Airflow image plus the pipeline venv; platform nodes |
| `log-anomaly/pipeline` | 1.61 GB | task pods only; the training node |
| `log-anomaly/mlflow` | 1.01 GB | |
| `log-anomaly/monitor` | 832 MB | |
| `log-anomaly/api` | 493 MB | |

Each is tagged with the last commit that changed an image input (values-only commits
keep the tag) and loaded with `kind load`. ECR and digests come in stage 11.

## What changed from the plan, and why

1. **The monitor as arrays alone didn't lower its peak.** The window dropped from 121 MB
   to 17 MB, but the peak was the drift reference: all 345,036 x 48 training rows were
   converted to pandas before sampling 5,000, and Arrow's memory pool kept the memory.
   Sampling now happens on the Arrow table and the pool's unused memory is released
   (`06`).
2. **MLflow's memory request was raised** from 512 Mi to 768 Mi (limit 1 Gi -> 1,280 Mi):
   with 2 workers it uses about 735 MB of anonymous memory (the `mlflow server` parent
   about 260 MB, each worker 310-350 MB), and its cgroup peaked at 1,006 MB against the
   old 1 GiB limit.
3. **ApiDown didn't work on Kubernetes as written.** `up == 0` needs a target; a
   Deployment scaled to 0 has none, so `up` has no series. The rule now also fires on
   `absent(up{job="api"})`, with a promtool unit test (`stale` series).
4. **The pipeline image needed the postgres provider** (Airflow core builds its DB
   engines on import, though a task uses only the API server) and a writable `/var/tmp`
   (DVC's site cache): the first two runs failed on these (`08`).
5. **The chart gives task pods the metadata-DB connection** (`SQL_ALCHEMY_CONN`), which
   Airflow 3 tasks don't use. Left as the chart sets it; stage 10 should remove it.
6. **Airflow chart 1.22.0 is the newest release (app 3.2.2)**; we run Airflow 3.4.0
   with it. It works here (migrations, the KubernetesExecutor's pod template, Simple
   auth), but it's a gap to re-check when a newer chart ships. The chart doesn't allow a
   termination grace period on the API server; the scheduler and DAG processor have 60 s.
7. **Argo CD's Redis is pulled from docker.io** (pinned by digest) instead of the chart's
   AWS public ECR mirror, and **the repo URL stays out of Git**: `kind_up.sh` puts it
   into the root Application from `.env`.
8. **Port-forwards stick to a pod**: after a rollout `kind_ports.sh` must be re-run.
9. **`kubectl top nodes` overstates use** (62-96%): it counts the node's file cache,
   mostly from loading the 3.3 GB Airflow image into it. The pods themselves used 18-44%
   of each platform node (`07`).
10. **Image loading dominates a rebuild**: about 7 minutes of `kind load` (the Airflow
    image into 4 nodes). On EKS the nodes pull from ECR instead.

## Next

For stage 9 (EKS):

- **Set the EKS nodes' maxPods to about 30** (with prefix delegation). EKS reserves
  `255Mi + 11Mi x maxPods` for the kubelet; with prefix delegation's default of 110
  pods, a t3.medium's allocatable drops to about 2.3-2.4 GiB, not the ~3.3 GiB this
  rehearsal budgets for.
- **Pin the EKS version** (a standard-support one) **and match kubectl to it.** This
  rehearsal ran Kubernetes 1.37 (kind's default); the kubectl first on the PATH was
  1.30.6, outside the supported skew, though everything used here worked.
- **This machine has three kubectl binaries:** the Google Cloud SDK's 1.30.6 (first on
  the PATH), Docker Desktop's 1.36.1 and WinGet's 1.34.3. Put the one matching the EKS
  version first.
- **Ship task logs to S3** (Airflow remote logging) **and clean up finished task pods**
  (`delete_worker_pods` back on): this rehearsal keeps them so `kubectl logs` works.

For stage 10 (security):

- **Remove the metadata-DB credentials from the task pods.** The chart gives them
  `SQL_ALCHEMY_CONN` and `AIRFLOW_CONN_AIRFLOW_DB`; Airflow 3 tasks talk only to the API
  server.

Carried from stage 7, still open: recalibrate the drift-share and live-quality thresholds
and minimum samples in stage 13.

## Files

| File | What |
|---|---|
| `01-kind-up-from-scratch.txt` | `kind_up.sh` steps and times |
| `02-mlflow-and-api.txt` | the registry on kind, `/info`, the replay and parity |
| `03-self-heal.txt` | delete and scale the API Deployment |
| `04-gitops-replicas.txt` | API replicas 1 -> 2 through Git |
| `05-pending.txt` | the 3500 Mi monitor, Pending, then reverted |
| `06-monitor-memory.txt` | the monitor's memory, before and after, and the step profile |
| `07-budget-and-memory-part-a.txt` | `check_budget.py --live`, `kubectl top`, memory per node |
| `08-pipeline-on-kind.txt` | the DAG runs on kind, the registry after them, timings |
| `09-prometheus-on-kind.txt` | targets and rule groups |
| `10-corruption-alerts.txt` | the corruption replay and alert timeline |
| `11-api-down.txt` | ApiDown through Git |
| `12-receiver-deliveries.txt` | every alert delivered to the monitor's receiver |
| `13-rebuild.txt` | `kind_down.sh`, `kind_up.sh`, the registry afterwards, the final budget |
| `commands.txt` | the commands, in order |
