# Stage 4: quality gates, model registry and pickle-free packaging (10 Dec 2026)

## What was proved

1. **Only runs that pass the gates are registered.** `python -m
   log_anomaly.registry.register` checks four gates (quality, champion,
   reproducibility, lineage), logs the gate report with the run and tags the
   run `gate_*`. If any gate fails, it creates no version and exits 1.
2. **A registered version carries its lineage.** Its version tags hold the
   commit, DVC hashes of the train and held-out features and of the parser,
   the parser version, the feature-columns hash, the threshold, the held-out
   metrics and every gate result. It also gets a short description and the
   alias `challenger`. Only aliases are used; registry stages are deprecated.
3. **A person promotes.** `scripts/promote.py` shows the version next to the
   current champion, asks y/N, moves `champion`, records `previous_champion`
   and clears `challenger`. `--rollback` moves `champion` back. Both were run
   by hand, with `y` typed at the prompt.
4. **The model contains no pickle.** The wrapper is logged as *models from
   code*: `pyfunc_model.py` is saved with the model, so MLflow cloudpickles no
   object. The Isolation Forest is a skops file, loaded with an explicit
   trusted-types list. The registered champion has 29 files, none of them a
   pickle, either by name or by content. It loads in a fresh process **with
   `MLFLOW_ALLOW_PICKLE_DESERIALIZATION=false`**, uses its own bundled code,
   and scores 200,000 held-out lines identically to `artifacts/model`
   (`model-check.txt`).
5. **The packaging changed no metric.** `train_metrics.json` is byte-identical
   to stage 3's (sha256 `5ad87745…`).

## Attempts

Gate settings (`params.yaml`, `gate:`): held-out F1 ≥ 0.50, held-out FPR ≤
1%, champion improvement ≥ 0.0 (so a tie passes).

| # | Attempt | Run | Quality | Champion | Reproducibility | Lineage | Outcome |
|---|---|---|---|---|---|---|---|
| 1a | `dvc repro` with a stale `dvc.lock` (see below) | `c92816e4` | pass | pass (no champion) | **fail**: `git_dirty=true` | pass | not registered, exit 1 |
| 1b | `dvc repro`, clean commit `7b515d4` | `39502fd6` | pass: F1 0.5362, FPR 0.09% | pass: no champion, quality gate only | pass | pass | **v1, `challenger`** |
| 2 | `promote.py --version 1` | | | | | | **v1 = `champion`** (previous: none), `challenger` cleared |
| 3 | weak: `--set n_estimators=5 --set max_samples=16` | `5c6cf81c` | **fail**: F1 0.0526, short by 0.4474; FPR 2.39%, over by 1.39% | **fail**: short by 0.4836 vs v1 | pass | pass | not registered, exit 1 |
| 4 | dirty: an uncommitted comment in `evaluate.py` | `a1cce77b` | pass | pass (tie) | **fail**: `git_dirty=true` on `b8beb8e` | pass | not registered, exit 1 |
| 5 | defaults again, clean commit `b8beb8e` | `f43bd4e6` | pass | pass: **a tie** (0.5362 vs 0.5362, logged metrics, same benchmark) | pass | pass | **v2, `challenger`**; `champion` still v1 |
| 6 | register run `f43bd4e6` again | `f43bd4e6` | | | | | "already registered as v2: no change", exit 0 |
| 7 | `promote.py --version 2`, then `--rollback` | | | | | | `champion` → v2 (previous: 1), then back to **v1** |

Attempt 1a wasn't planned, but it's a real catch. DVC was hashing
`__pycache__/*.pyc` inside the code dependencies, a bug present since stage 2.
Bytecode is rewritten whenever Python recompiles, so after a branch switch
the parse and features stages looked changed and re-ran, although no source
had changed. DVC rewrites `dvc.lock` after each stage, so `train` ran on a
dirty tree and the reproducibility gate refused the run. The fix:
`.dvcignore` now ignores `__pycache__/` and `*.pyc`. The parser and feature
outputs kept their hashes.

## The champion comparison

The two F1 values must come from the same benchmark:

- **Same held-out features and parser version** (`dvc_md5_features_heldout`,
  `parser_version`): compare the logged metrics. This was the path in attempts
  3–5.
- **Otherwise:** re-score the champion on the current held-out raw lines with
  its own pyfunc, so each model uses its own parser. If the candidate isn't on
  the current benchmark either, re-score it the same way. The path is
  recorded in the gate report and as the version tag `gate_champion_path`.

The tests cover the re-score path with the scoring mocked. It was also run
live once: re-scoring v1 on all 2.54 M held-out lines gave F1 0.5362273579,
the same as its logged metric, in 26 s (`model-check.txt`).

## Registry state at the end (`registry-state.json`)

| Version | Aliases | Run | Commit | Held-out F1 | `previous_champion` |
|---|---|---|---|---:|---|
| v1 | `champion` | `39502fd6` | `7b515d4` | 0.5362 | none |
| v2 | (none) | `f43bd4e6` | `b8beb8e` | 0.5362 | 1 |

`challenger` was cleared when v2 was promoted, and the rollback moved only
`champion`. Both versions have every gate at `pass`.

## Screenshots

Screenshots: to be added.

How to take them, with the services running, at http://127.0.0.1:5000:

1. **`registry-versions.png`:** click **Models** in the left bar, then
   **log-anomaly-detector**. The page lists v1 and v2 with their aliases
   (`champion` on v1). Capture the description and the versions table.
2. **`registry-version-1.png`:** on that page, click **Version 1**. Show
   the description and the **Tags** panel: lineage, gate results, metrics and
   `previous_champion`. Expand the panel if some tags are hidden.

## Next

- **Stage 5: the reproducibility gate will ignore `dvc.lock`, and only
  `dvc.lock`.** In a pipeline run, `dvc repro` rewrites `dvc.lock` after each
  upstream stage, so `train` always sees it as modified (attempt 1a). The data
  hashes it records are already on the run as tags
  (`dvc_md5_features_train`, `dvc_md5_features_heldout`, `dvc_md5_parser`),
  so ignoring it loses no lineage. Any other uncommitted change, code
  included, still fails the gate.

## Files

- `registry-state.json`: the registered model, its aliases, and each version's
  tags and description, exported after the rollback.
- `gate-reports/`: the gate report each attempt logged with its run
  (`gates/gate_report.json`), named by attempt.
- `model-check.txt`: the registered champion's files, the fresh-process load
  with pickle disabled, the parity check, and the live re-score.
- `commands.txt`: commands and trimmed output, in order.
