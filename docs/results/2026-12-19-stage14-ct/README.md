# Stage 14: continuous training on local Compose (18–19 Dec 2026)

**Result:** new data made the pipeline retrain by itself, with no trigger. The
model it trained was **rejected by the quality gate** (held-out FPR 1.87%, above
the 1% limit), so no challenger was registered from the new data.

**Setup:** branch `feat/stage14-ct`, Compose started with
`PIPELINE_GIT_REF=feat/stage14-ct`, so the DAG ran every 15 minutes on that
branch (`PIPELINE_SCHEDULE "*/15 * * * *"`). Local champion before the proof: v7,
held-out F1 0.5362, FPR 0.09%.

## The scheduled runs (times UTC)

| Run | Commit | Data version | Stages | Outcome |
|---|---|---|---|---|
| `scheduled__2026-12-18T23:30` | `2e3a334` (code: schedule, `data/ct` empty) | `0b061023+63465043` | ran features, train | registered **v9** as challenger (identical to v7: F1 0.5362) |
| `scheduled__2026-12-18T23:45` | `2e3a334` | `0b061023+63465043` | none | **skipped**: already processed (key `9d82a029f4104c9a`) |
| `scheduled__2026-12-19T00:00` | `afab4a9` (`dvc.lock` from the 23:30 run) | `0b061023+63465043` | none, all four skipped by DVC | **skipped**: "no new model: the train stage was up to date" |
| `scheduled__2026-12-19T00:15` | `bc05679` (CT slice published) | `0b061023+5c4e04d6` | ran features (245 s), train (31 s) | **rejected** by the quality gate |

The CT slice was published as `data/ct/ct.log` = `data/splits/ct.log` (md5
`79aa8d14…`, 192 MB), with `dvc add data/ct` and `dvc push`. The new data version
was in the run key (`b205e005a150b7ad`) and the summary (`+5c4e04d6`). The
training run is tagged `dvc_md5_data_ct = 5c4e04d6a327370d1b4ec6ffd8f2638a.dir`.

## The gate decision (run `8e519547`, trained on train + CT)

| Held-out (143,765 blocks) | v7 champion / v9 | Train + CT |
|---|---|---|
| F1 | 0.5362 | 0.7519 |
| Precision | 0.9332 | 0.6242 |
| Recall | 0.3762 | 0.9452 |
| FPR | 0.09% | **1.87%** (limit 1%) |
| ROC AUC | 0.9787 | 0.9796 |
| Threshold | 0.69188 | 0.43375 |

Gates: quality **fail** (FPR), champion pass (F1 above v7's), reproducibility
pass, lineage pass. The overall result is a rejection, recorded on the run.

**Why the threshold dropped:** validation is now the newest 10% of train + CT,
all from the CT period. Those blocks score lower, and 5,577 of them are tied at
the quantile (455 before). Set on them, the threshold flags 4.8% of held-out
blocks, not 1.3%: recall rises, and so do false positives. Nothing was tuned to
make the model pass.

## After the proof

The publish commit (`bc05679`) is reverted on the branch, so main gets the CT
mechanism with an empty slice and keeps training the train-only model. The
published data stays in the local object store and in this record.

## Next

A design question, for a future ML change: with the CT slice in training,
validation is drawn from the CT period. Its scores give a low threshold (5,577
validation blocks tied at the quantile) and a held-out FPR of 1.87%. One fix is
to keep validation in the train period (fit on train + CT, threshold from the
last 10% of train blocks); any fix goes through the same gates.
