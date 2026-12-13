# Stage 9: the platform on EKS (sandbox session 2)

Date: 12 Dec 2026 (local, UTC-5; the later checks ran after midnight UTC, 13 Dec).
Branch `main` at `8383c19`, then `74ac87a` (model pin). Text evidence only; every
output here is trimmed, and the account ID is replaced with `<account-id>`.

The training pipeline ran on EKS from Git: Airflow's KubernetesExecutor ran one task pod
per stage. It registered model v1 in a new account's registry, a person promoted it, Git
pinned it, and Argo CD deployed the API serving it. Then the API was tested for
self-heal, drift revert and a node drain, and the alerts were tested end to end, to an
email through SNS.

## Checks

| # | Check | Expected | Observed |
|---|---|---|---|
| 1 | DAG run 1, `force_all=false`, new account | the stages run: S3 has no outputs yet | **wrongly skipped**: split → register ~3 s each, success, nothing registered. The run-or-skip check didn't notice that S3 lacks the stage outputs (follow-up below) |
| 2 | DAG run 2, `manual__2026-12-13T01:02:18`, `force_all=true`, commit `6ee6f46` | v1 registered | ran split, parse, features, train in **8 min 14 s**, then **rejected by the reproducibility gate**: `git_dirty=true: vc.lock`. Cause: a parsing bug, see below. Fixed in PR #18 |
| 3 | images run #16 (merge of PR #18) | build, push, sign, tag commit | success on **attempt 2** (attempt 1 failed in Cosign/Rekor); tag `36471ba21e20`; tag commit `8383c19`; the Airflow pods restarted on the new tag |
| 4 | DAG run 3, `manual__2026-12-13T01:48:09`, `force_all=true`, commit `8383c19` | v1 registered | **8 min 26 s**; **registered v1 (challenger)**; all four gates pass, `git_dirty: true`, `git_changes: ["dvc.lock"]` (accepted as pipeline output) |
| 5 | `promote.py --version 1` (human gate) | v1 becomes champion | held-out **F1 0.5362**, precision 0.9332, recall 0.3762, FPR 0.0884%; no previous champion; **champion → v1**, challenger cleared |
| 6 | Pin v1 in Git (`api.modelVersion: 1`, PR #19, `b9b2e62`) | Argo CD deploys 2 API pods on v1 | 2 pods Running on 2 different nodes; `/health/ready` ready, v1; `/info`: run `725f6fdb`, threshold 0.689340920800347, loaded in 2.0 s, app `git_sha` `36471ba21e20` |
| 7 | Replay 2,000 held-out blocks through the port-forward | scored, no failures | 2,000 blocks in 40 requests, **0 failed**, 0 unknown lines; p50 186 ms, p95 266 ms, p99 537 ms; **tp 32, fp 26, fn 3, tn 1939 (F1 0.6882)**, the same as stage 6 (Docker) and stage 8 (kind) |
| 8 | Parity on 200 blocks vs the registry's v1, scored on the laptop | identical | **197 of 200** identical scores, max diff 1.11e-16, 197 same `is_anomaly`. The 3 others are **boundary ties at 1 ulp**: harmless, see below |
| 9 | Self-heal: `kubectl delete deployment api` (03:06:14 UTC) | Argo CD recreates it | recreated **at once** (same template hash `c7d6fd677`); both pods ready **16 s** later. The API was down for those ~16 s, as expected when the Deployment itself is deleted |
| 10 | Drift: `kubectl scale deploy/api --replicas=3` (03:07:13 UTC) | reverted to Git's 2 | **2/2** at the next check; Argo CD reverted it (the revert time wasn't measured) |
| 11 | Node drain with an in-cluster probe (`/health/ready` every second) | API stays up | `kubectl drain` on the node holding one API pod, 03:09:33 UTC; the pod was rescheduled to another node and Running by 03:09:55. **0 non-200 responses** in the whole probe log (03:09:28 to 03:10:05 shown, all 200). Grafana, metrics-server and the Airflow DAG processor were rescheduled in about 2 min |
| 12 | Alerts by email: a corrupted replay (a SIMULATION), then a clean one | `UnknownLineRateHigh` and `FeatureDriftDetected` fire, are mailed through SNS, then resolve | SNS subscription confirmed; 9 rules loaded. Corrupted: 12,000 blocks at 30%, 0 failed, **30.07% unknown lines**; **`[WARNING] UnknownLineRateHigh FIRING` mailed at 03:28 UTC**; drift share **0.26** against 0.2. Clean: 25,000 blocks, 0 failed. **Both alerts resolved**, drift only once the corrupted records had left the monitor's 15-minute window. Details below |

## The DAG runs

| Task | Run 2 (rejected) | Run 3 (v1) |
|---|---|---|
| resolve_ref | 2.36 s | 8.3 s |
| check_already_done | 2.74 s | 2.92 s |
| split | 1 min 47 s | 1 min 35 s |
| parse | 1 min 52 s | 1 min 52 s |
| features | 3 min 12 s | 3 min 16 s |
| train | 29.8 s | 28.2 s |
| register | 10.2 s | 10.7 s |
| summary | 515 ms | 507 ms |
| **Total** | **8 min 14 s** | **8 min 26 s** |

```
# run 2
SUMMARY: commit 6ee6f46 (main), data 0b061023, key 12530e89acd9f6e4: ran split, parse, features, train; skipped nothing: rejected (reproducibility: the run was trained from uncommitted changes (git_dirty=true: vc.lock) on commit 6ee6f46: commit, then retrain)
# run 3
SUMMARY: commit 8383c19 (main), data 0b061023, key 45b8a0660fba1e14: ran split, parse, features, train; skipped nothing: registered v1 (challenger)
```

**Why run 2 was rejected.** Each task pod reruns its stage in a fresh clone, and DVC
rewrites `dvc.lock`: expected pipeline output, and the gate already accepted it. But
`_git()` stripped the whole `git status --porcelain` output, so the first line,
`" M dvc.lock"`, became `"M dvc.lock"`, and slicing at column 3 gave `vc.lock`, which the
gate didn't recognise. PR #18 (`36471ba`) parses the raw line and keeps the rule in one
function, `gates.pipeline_generated`: `dvc.lock` and the DVC stage outputs in `dvc.yaml`.
Any other change still rejects the run. It also logs the training `dvc.lock` on the
MLflow run as `lineage/dvc.lock`.

## v1 in the registry

| | |
|---|---|
| run | `725f6fdb92a64d2487b005983fbde9fa` |
| git_sha | `8383c195b2a6c955490f8ed9b12e54d02ad61c07` |
| dvc_md5_features_train | `41124bf1f1970934946aaccf678d4ad2` |
| dvc_md5_features_heldout | `4c3a19146898d14a9df85f7b0777ab12` |
| dvc_md5_parser | `b1df2412a61c5fff716b06618e736283.dir` |
| parser_version | `3a9ebcec2e195f80` (the same as stages 3 to 8) |
| threshold | `0.689340920800347` |
| held-out | F1 0.5362, precision 0.9332, recall 0.3762, FPR 0.0884% |
| gates | quality, champion (path: none), reproducibility, lineage: all pass |
| aliases | `challenger` at registration; `champion` after `promote.py` |

## Parity: 3 boundary ties at 1 ulp

`replay.py` counts a score as identical only when the difference is exactly 0.0. It
counts `same is_anomaly` separately, comparing the API's verdict with the local one. A
block is flagged when `score > threshold` (strictly). Re-scoring the first 200 blocks
with `.replay/model-v1-eks` on the laptop, the 3 blocks that differ are:

| Block | API score (EKS) | Local score (laptop) | API − local | API is_anomaly | Local is_anomaly |
|---|---|---|---|---|---|
| blk_-3303491852839878065 | 0.689340920800347 | 0.6893409208003471 | −1.11e-16 | False | True |
| blk_-7537194724118178797 | 0.689340920800347 | 0.6893409208003471 | −1.11e-16 | False | True |
| blk_-6868216566962064474 | 0.689340920800347 | 0.6893409208003471 | −1.11e-16 | False | True |

- **What the 3 blocks are:** the threshold is a quantile of the validation scores, so it
  equals a real block's score. These 3 blocks (21 lines, no unknown lines) have exactly
  that score; so do 46 of the 2,000 replayed blocks.
- **Why EKS says False:** the API runs on the same kind of machine that trained v1. It
  reproduces the threshold bit for bit, and `score > threshold` is false.
- **Why the laptop says True:** it computes the same score one ulp higher
  (1.11e-16 at this value), which is above the EKS threshold.
- **Why stages 6 and 8 got 200 of 200:** the laptop-trained model had threshold
  `0.6893409208003471`, one ulp higher, and was compared on the same machine.

So this is a floating-point difference between CPUs, not a counting bug or a real
scoring difference. The API on EKS is correct.

## Monitoring: alerts by email

Alertmanager publishes to the SNS topic `log-anomaly-alerts` (sigv4, as its pod's role
through Pod Identity), and the topic mails the confirmed subscription. The subject leads
with the severity.

| Replay | Blocks | Failed | Unknown lines | tp | fp | fn | tn | Precision | Recall | F1 | FPR |
|---|---|---|---|---|---|---|---|---|---|---|---|
| corrupted (30% of lines, a SIMULATION) | 12,000 | 0 | 30.07% | 137 | 0 | 343 | 11,520 | 1.0000* | 0.2854* | 0.4441* | 0%* |
| clean | 25,000 | 0 | - | 278 | 1 | 413 | 24,308 | 0.9964 | 0.4023 | 0.5732 | 0.0041% |

\* computed from the counts (the replay printed the counts).

- **Firing:** `UnknownLineRateHigh` was mailed as `[WARNING] UnknownLineRateHigh FIRING`
  at 03:28 UTC. `FeatureDriftDetected` fired on a drift share of 0.26 (threshold 0.2).
- **Resolved:** both were mailed again as resolved. They clear at different speeds, by
  design: the unknown-line rate is a Prometheus rate over 5 minutes, so it clears within
  about 5 minutes of the clean replay (plus the rule's 2-minute `for`); drift is computed
  by the monitor over its 15-minute window of captured requests, so it clears only once
  the corrupted records have left that window.
- **Quality under corruption:** precision stayed at 1.0 but recall fell (0.29 against
  0.40 clean): corrupted lines become `unknown`, which hides some of the templates that
  make a block anomalous. That's the reason the unknown-line rate is alerted on.

## What changed from the plan, and why

1. **The reproducibility gate rejected the first real EKS training run** (check 2): a
   parsing bug, fixed in PR #18 and re-run (check 4).
2. **Run-or-skip skipped every stage on a new account** (check 1): it decides from
   `dvc.lock` and `dvc status`, which don't show that S3 is empty. Worked around with
   `force_all=true`.
3. **The images workflow needed a re-run**: attempt 1 failed in the Cosign/Rekor step
   (signing); attempt 2 passed. But the publish job skipped any image whose tag was
   already in ECR, signing included, so the image whose signing failed was most likely
   left **pushed but unsigned** in this account. Fixed in the follow-up PR: signing is
   retried, and "already done" means verified as signed and attested.
4. **Parity is 197 of 200, not 200 of 200**, because the model was trained on EKS
   and compared on the laptop (see above).
5. **Replay latency is about 4x stage 8's** (p50 186 ms vs 43 ms): it goes through a
   `kubectl port-forward` from the laptop to EKS, not inside the cluster. It isn't a
   measure of the API's own latency.

## Next

- **Run-or-skip: refuse to skip when S3 lacks a stage's outputs**, so the first run on a
  new account needs no `force_all`. *Done in the follow-up PR (`dvc status --cloud`).*
- **Parity check with a tolerance** in `replay.py`: count scores within, say, 1e-9 as
  matching, and report boundary ties (score = threshold) separately from real verdict
  mismatches. *Done in the follow-up PR; on this run's data it reports "200 of 200 match
  within 1e-09; 3 boundary ties".*
- **Consider moving the threshold off a tied value** (for example, the midpoint up to
  the next distinct validation score): 46 of 2,000 held-out blocks (2.3%) sit exactly on
  it, so their verdict depends on the last bit of the score. This changes the model, so
  it's a separate decision.
- **The API image size printed by CI** (unpacked 163 MB, compressed ~162 MB) needs
  checking. Unpacked and compressed shouldn't be nearly equal, and the local build is
  about 493 MB unpacked. *Follow-up PR: with Docker's containerd image store, `docker
  image inspect .Size` is the compressed size; CI now measures the filesystem inside
  the image instead. Locally: api 454 MB on disk, ~182 MB compressed.*
- **Measure in-cluster latency** (a replay from a pod) instead of through a port-forward.

## Files

| File | What |
|---|---|
| `README.md` | the checks, the DAG runs, v1's lineage, the parity investigation, the alerts by email |
| `commands.txt` | the commands, in order |
