# Stage 5: Airflow orchestration of the DVC pipeline (10 Dec 2026)

Airflow 3.4.0 (LocalExecutor, Docker Compose) runs the DAG
`log_anomaly_training`:

```
resolve_ref → check_already_done → split → parse → features → train → register → summary
```

Each task clones the pushed commit into a fresh workspace, pulls only its
stage's inputs from the object store, runs one `dvc.yaml` stage, pushes its
outputs, hands `dvc.lock` on through XCom and deletes the workspace. `register`
gates and registers the exact MLflow run the DAG run trained.

## Scenarios

| # | Scenario | Expected | Observed |
|---|---|---|---|
| 1 | Full run, `force_train=true` (`s1-full-run`, commit `343da6f`) | All tasks succeed; upstream stages skipped as up to date; train runs; the run passes the gates and is registered with `pipeline_key`, `airflow_dag_run_id`, `git_ref` and a `dvc.lock` artifact | **success, 168.6 s.** split/parse/features skipped in ~3 s each, nothing downloaded; train ran in 26.5 s (6 files fetched, 7 pushed); **v3 registered, `challenger`** (champion v1 kept: a tie). All four gates pass, `git_dirty=false`. `check_already_done` needed 3 tries: MLflow rejected the `mlflow:5000` Host header (fixed with `--allowed-hosts` while the run was retrying) |
| 2 | Same trigger again (`s2-idempotent`) | Stops after `check_already_done`: "already processed", nothing trained or registered | **success, 11.3 s.** "already processed: registered (run dc5fd214)"; split → register skipped, summary ran |
| 2b | Rerun after the idempotency fix (commit `39bc16a`): a new full run `s2r-train`, the same trigger again (`s2r-idempotent`), then the same trigger after deleting the run's `pipeline_outcome` tag, as if the final tagging had failed (`s2r-no-finalize`) | `s2r-train` registers; both later triggers stop at "already processed" | `s2r-train`: **success, 58.0 s, v6 registered** (`challenger`). `s2r-idempotent`: **success, 6.9 s**, "already processed: registered (run a6b3d7fe)". `s2r-no-finalize`: **success, 9.2 s, same line**: found through the registered version, whose run carries `pipeline_key` from training. split → register skipped in both |
| 3 | Two triggers 4 s apart (`s3-first-no-force`, `s3-second-force`) | `max_active_runs=1`: the second waits queued, then runs after the first | Second queued at 16:58:06, **started 16:58:27.04, after the first ended at 16:58:26.79**: no overlap. The first (new key, `force_train=false`) skipped all four stages, "no new model: the train stage was up to date" (23.3 s); the second was "already processed" (9.8 s) |
| 4 | Object store stopped during the run (`s4-retry-final`, commit `e532659`) | train fails on the transient error, is retried by Airflow, succeeds once the store is back; gates not retried | **success, 202.5 s.** train try 1: `dvc pull` failed after 122 s ("Could not connect to the endpoint URL"), task `up_for_retry`; store started; **train try 2 succeeded** (26.4 s); register ran once: **v5, `challenger`** |
| 5 | Nothing left behind | No workspaces, clones, DVC caches or outcome files after the runs | `/opt/airflow/workspaces` empty (0 entries), no outcome files in the container, `.airflow/workspaces` on the host 0 bytes. 27 workspaces were created across the runs, each logged as deleted (also the failed train try 1) |

`s4-retry` (commit `07cbb13`) is an earlier run of scenario 4, kept for
comparison: there train also retried in-process, so try 1 took three
`dvc pull` attempts (108 + 30 + 31 s) before Airflow's retry. That doubled
retry layer was removed in `e532659`; only `register` keeps an in-process
retry (it is not retried by Airflow, because the gates must not run twice).

## Run durations

| Run | Duration | Notes |
|---|---|---|
| s1-full-run | 168.6 s | ~110 s of it were the `check_already_done` retries |
| s2-idempotent | 11.3 s | |
| s3-first-no-force | 23.3 s | |
| s3-second-force | 9.8 s | waited 21 s queued |
| s4-retry | 262.2 s | two retry layers (superseded) |
| s4-retry-final | 202.5 s | ~150 s with the store down |
| s2r-train | 58.0 s | a normal training run, no retries |
| s2r-idempotent | 6.9 s | |
| s2r-no-finalize | 9.2 s | |

A normal run that trains takes about 1 minute (`s2r-train`: 58 s): about 3 s
per skipped stage, 26 s for train, 7 s for register.

## Registry after stage 5

`champion` = v1 (unchanged; promotion stays a human step), `challenger` = v6.

| Version | DAG run | Commit | Why it exists |
|---|---|---|---|
| v3 | `s1-full-run` | `343da6f` | scenario 1 |
| v4 | `s4-retry` | `07cbb13` | the first run of scenario 4, before the double retry layer was removed. Each commit gives a new idempotency key, so it trained and registered again; kept as a record, never promoted |
| v5 | `s4-retry-final` | `e532659` | scenario 4 |
| v6 | `s2r-train` | `39bc16a` | scenario 2b, the first run of the idempotency fix |

All four have the same held-out metrics as v1 (F1 0.5362), `git_dirty=false`,
`git_changes=[]`, the tags `pipeline_key`, `airflow_dag_run_id`, `git_ref`
and a `pipeline/dvc.lock` artifact. Full tags: `registry.txt`.

## Memory and disk

| | Added by Airflow |
|---|---|
| Memory, idle | scheduler 520 MiB, api-server 299 MiB, dag-processor 192 MiB: **~1.0 GiB** |
| Memory, training | the scheduler (LocalExecutor runs tasks inside it) peaks at **1.32 GiB** for a few seconds |
| Image | `log-anomaly/airflow:3.4.0` **3.32 GB** (base 2.38 GB + 0.94 GB: the pipeline venv with DVC, our package) |
| Database | `airflow` database 12 MB in the shared Postgres |
| Host | `.airflow/logs` 576 KB after these runs; `.airflow/workspaces` empty |

## Files

- `run-<run id>.txt`: DAG run state and note, task states with try numbers
  and durations, and the key log lines of every try (trimmed).
- `s2r-no-finalize-setup.txt`: the run's tags before `s2r-no-finalize`, and
  the deleted (then restored) `pipeline_outcome`.
- `s3-queue-snapshots.txt`: run states while two runs were triggered.
- `s4-timeline.txt`: when the object store was stopped and started.
- `s5-nothing-left.txt`: workspace and disk checks.
- `registry.txt`: aliases and the tags of v3–v5.
- `resources.txt`: `docker stats`, images, volumes, databases.
- `commands.txt`: how each scenario was run.

## Notes

- The run tag `git_changes=[]` in every run: no upstream stage ran, so the
  `dvc.lock` handed to train was the committed one. The new reproducibility
  rule (only `dvc.lock` may differ) is covered by unit tests.
- The gate code and thresholds come from the commit being run, like the
  pipeline. A commit could therefore loosen its own gates; stage 12 (promotion
  by pull request) is where that is reviewed.
- **Idempotency doesn't depend on the final tagging.** train.py tags the
  MLflow run with `pipeline_key`, `airflow_dag_run_id` and `git_ref` when the
  run is created. `check_already_done` counts a run as processed if the final
  step recorded `pipeline_outcome`, if the run has a registered version, or if
  its gates failed (`gate_result=fail`). Tested in
  `tests/test_pipeline_mlflow.py` ("registered, final tagging failed → the next
  trigger is skipped") and shown live by `s2r-no-finalize`.
- **A retried train leaves no orphan.** Before gating, `register` finds the
  runs that earlier tries of the same DAG run logged (same `pipeline_key` and
  `airflow_dag_run_id`). It marks each FAILED and tags it `superseded=true`
  and `superseded_by=<the new run ID>`. A superseded run never counts as
  processed, and a registered run is never superseded. This is covered by unit
  tests, not shown live: in both scenario 4 runs, train failed before it
  logged a run.
