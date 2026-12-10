# Fix: pipeline run-or-skip and portable model code paths (10 Dec 2026)

Two fixes found in stage 6 (`../2026-12-10-stage6-api/08-found-train-dry-run.txt`):

1. **Run or skip.** A DAG run with `force_train=false` failed at `train`
   whenever the stage was out of date. The dry run that decided "run or skip"
   crashed on the missing inputs, and Airflow retried that crash 3 times. Now:
   - each stage decides from `dvc status <stage> --json` and `dvc.lock`, before
     anything is downloaded, and logs its reasons;
   - an undecidable stage is a `PermanentError`, which fails the task at once
     (`AirflowFailException`, no retries);
   - the train stage depends only on the code the model ships, plus
     `packaging.py` and `training/`. The API, registry and orchestration code
     retrain nothing;
   - `dvc.lock` is refreshed.
2. **Portable model code paths.** MLflow recorded the absolute path that
   `pyfunc_model.py` was saved from. Models trained on Windows (v1) couldn't
   load on Linux without the API's patch. New models record the file name
   only, and bundle only the scoring code. The API keeps its patch for older
   versions, and logs a warning when it uses it.

Both runs used the branch `fix/pipeline-run-or-skip`, with the Airflow image
rebuilt from it. Check 9 is the same trigger on `main`, after the merge
(added on the stage 7 branch, so `main` is never committed to directly).

## Checks

| # | Check | Expected | Observed |
|---|---|---|---|
| 1 | `force_train=false` on `a1f22b0` (code changed, `dvc.lock` stale) | train **runs** because its deps changed, the other stages skip; the new model is gated and registered as challenger; v6 stays champion | **success in 76.5 s**, 1 try per task. split, parse, features: "up to date, skipped (nothing downloaded)" in about 3.7 s each. train: "runs because: … `src/log_anomaly/training` modified" and ran in 31.4 s. **v7 registered as challenger (champion: v6)** (`01-run-p1-train-runs.txt`) |
| 2 | Refresh `dvc.lock` from that run (its `pipeline/dvc.lock` artifact), committed as `8d40029` | only the train entry changes | train's deps are now the 7 narrow paths instead of `src/log_anomaly`, and its model output has 20 files instead of 32 (`02-dvc-lock-refresh.txt`) |
| 3 | `force_train=false` on `8d40029` | **all four stages skip**, no new model | **success in 24.7 s**: "ran nothing; skipped split, parse, features, train: no new model: the train stage was up to date" (`03-run-p2-all-skipped.txt`) |
| 4 | API image rebuilt from `a1f22b0`, `MODEL_VERSION=7` | ready; **no fallback warning** | ready, `/info` v7, run `ffc60147`, loaded in 1.0 s; no WARNING line. Its MLmodel records `model_code_path: pyfunc_model.py` and bundles only `features`, `parsing`, `patterns.py`, `pyfunc_model.py`, `serving_model.py` and `__init__.py` (`04-api-v7-v1-v6.txt`) |
| 5 | Same image, `MODEL_VERSION=1` | ready, **with the fallback warning** | ready, `/info` v1, plus `WARNING … v1 records a Windows model_code_path (logged before the portable-path fix): read as its file name` |
| 6 | Pin set back: `MODEL_VERSION=6` | `/info` shows v6 | ready, `/info` **v6**, run `a6b3d7fe`, no warning (v6 was trained on Linux) |
| 7 | 200 held-out blocks through the API, on v1, v7 and v6 | identical scores (same data and params) | **200 of 200 identical scores and `is_anomaly`** for v7 vs v6 and v7 vs v1 (max abs diff 0.0) (`05-replay-parity.txt`) |
| 8 | Registry | v7 challenger, v6 champion, nothing promoted | aliases `{'challenger': '7', 'champion': '6'}` (`06-registry.txt`) |
| 9 | `force_train=false` on **`main`** after the merge (`7e89234`, PR #8), DAG run `m1-main-no-force` | all four stages skip, no new model | **success in 24.4 s**, 1 try per task: split, parse, features and train "up to date, skipped (nothing downloaded)"; "no new model: the train stage was up to date". Before the fix, the same trigger on main failed at train after 3 tries (`../2026-12-10-stage6-api/08-found-train-dry-run.txt`) (`07-run-m1-main-no-force.txt`) |

## Notes

- **Why v1 and v6 still load on the new image.** The API refuses any model
  whose bundled scoring code differs from the image's. So `serving_model.py`
  (bundled with every model) is left byte-identical. The new code
  (`MODEL_CODE_FILES`, the narrower bundle, the portable save and log) lives
  in `packaging.py`, which isn't bundled. A change there never makes a
  registered version unservable. `serving_model.pyfunc_kwargs` can move into
  `packaging.py` the next time the scoring code changes anyway.
- **Why every dep shows "modified" in check 1**, including unchanged files
  like `patterns.py`: the stale `dvc.lock` listed only `src/log_anomaly` as a
  whole, so to DVC each new, narrower dep path differs from the lock. The
  `dvc.yaml` change alone would have made the stage run.
- **v6's path** is an absolute Linux path (it was trained in the Airflow
  container), so it loads on Linux without the fallback. It still isn't
  portable to Windows. Every model trained from now on records just the file
  name.
- **The `.dvc` folder bug.** The `*.dvc` file search also matched the `.dvc/`
  folder, which would have crashed every clone. The unit tests didn't catch
  it; a dry check on the working tree before the first live run did. It's
  fixed and covered by `test_decide_reads_the_dvc_files_in_a_real_layout`.

Commands: `commands.txt`.
