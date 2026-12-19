# Stage 12–13 on EKS: model release by canary (sandbox sessions 3 and 4, 13 Dec 2026)

Two fresh Pluralsight sandbox accounts (`<account-a>`, `<account-b>`), started from
code with `docs/runbook-eks.md`. Times are local (UTC−5) unless marked UTC.

## Checks

| # | Check | Result |
|---|---|---|
| 1 | v1 rebuilt in a second account, from a different commit | **identical** to session 2's v1 (see "Reproducibility across accounts") |
| 2 | Images workflow with the SBOM attached in ECR as an OCI referrer (PR #23) | all 5 images pushed, signed (Cosign keyless), SBOM attached, attested; tag `fd4b27cda868` committed. Green again after PR #24 (`8dc67db991f7`) and PR #25 (`6e9153109827`) |
| 3 | API in a new account, before v1 exists | pods Running 0/1 (readiness refuses: no model); once v1 was registered they turned 1/1 **by themselves** (model-load retry), no restart |
| 4 | `champion` for v1 | set by the **reconciler**, no `promote.py` (`previous_champion: none`) |
| 5 | Image canary 1 (hash `5bcd75cf48`), no traffic | AnalysisRun `api-5bcd75cf48-2-1` **Inconclusive** → Rollout **paused** (never passes by default) |
| 6 | Same canary, in-cluster replay + resume | `…-2-1.1` **Successful** (25%) → `…-2-3` **Successful** (50%) → **Healthy**, step 4 of 4 |
| 7 | Image canary 2 (the threshold fix, hash `5d449f898`) | `…-3-1` Inconclusive → resume → `…-3-1.1` Successful → `…-3-3` Successful → **Healthy** |
| 8 | v2 trained (DAG `{"git_ref": "main"}`) | `commit 395e630 (main), data 0b061023: ran parse, features, train; skipped split: registered v2 (challenger)`; gates pass (champion gate: tie with v1) |
| 9 | **v2 released by model canary** | `propose_model.sh 2` → PR #26 (one line, `modelVersion: 1` → `"2"`) → merge → canary (hash `5564765cb5`): `…-4-1` **Successful** at 25% (v2's anomaly rate matched v1's on live traffic) → 50% → **Healthy**, step 4 of 4 |
| 10 | Registry after the v2 canary | within 2 minutes: **v2 = `champion`, `previous_champion: 1`**; v1 no alias |

## Reproducibility across accounts

| | Session 2 v1 (account `<account-c>`) | Session 3 v1 (account `<account-a>`) |
|---|---|---|
| Commit | `8383c19` | `c6c8be4` |
| Held-out F1 / precision / recall / FPR | 0.5362 / 0.9332 / 0.3762 / 0.0884% | 0.5362 / 0.9332 / 0.3762 / 0.0884% |
| Threshold | 0.689340920800347 | 0.689340920800347 |
| `dvc_md5_features_train` | `41124bf1f1970934946aaccf678d4ad2` | same |
| `dvc_md5_features_heldout` | `4c3a19146898d14a9df85f7b0777ab12` | same |
| `dvc_md5_parser` | `b1df2412a61c5fff716b06618e736283.dir` | same |
| `parser_version` | `3a9ebcec2e195f80` | same |

## v2 (stage 13: the threshold off the tie)

- Problem 44 (stage 9): the threshold equalled a real validation score, so tied blocks
  sat exactly on it and parity differed across CPUs by 1 ulp.
- Fix (PR #25): the threshold is the midpoint between the quantile and the next distinct
  validation score: 0.689340920800347 → **0.6918826095397421**; 455 validation blocks
  were tied at the old value. Held-out metrics **identical** (F1 0.5362).
- v2 went through the full release path: retrain → gates → challenger → one-line PR →
  canary with live analysis → `champion` updated by the reconciler.

## How the traffic was driven

The canary analysis needs ≥ 50 requests per check. Traffic came from a throwaway pod in
the cluster, through the `api` Service (a port-forward would pin one pod):
`python scripts/replay.py --url http://api:8000 --blocks 40000 --batch 25 --rate 2`
(the runbook's "Release a new model on EKS" checklist).

## What differed

- The first DAG run in account `<account-b>` (no `force_all`) ran `split` (the S3 check
  saw no outputs: correct), then failed in `parse`: `dvc status --cloud` printed a warning
  after its JSON (problem 53, fixed in PR #24).
- Two images runs failed at the AWS login after the sandbox had expired, because
  `AWS_ACCOUNT_ID` was still set. Not a code problem; the checklist deletes it at the end
  of each session.
- `eks_down.sh` was not run (the accounts were deleted by Pluralsight).
