# Stage 12: model CD with an Argo Rollouts canary, on kind

Date: 13 Dec 2026 (times local, UTC-5). Branch `feat/stage12-canary` at `ea350e5`
(images `9eb29f0c6956`). The tests ran on a throwaway branch, `test/stage12-kind`, which
Argo CD synced from and which was deleted afterwards; its commits only changed
`values-kind.yaml` (a version pin, and in test 2 a test-only analysis limit) or reverted
one. Text evidence only.

**The canary is proven on kind.** On EKS it splits by replica count, as on kind; the ALB
path (stage 16, optional) is built and tested offline, not yet run on EKS.

## Set-up

- kind (`scripts/kind_up.sh`), 4 platform and 1 training node, Kubernetes 1.37.0; the
  `api` Rollout with 2 replicas, `canary.trafficRouting: none` (split by pod count).
- Registry: versions 1-8 of `log-anomaly-detector`, all through the gates (the same
  model retrained; threshold 0.689341); `champion` v6 at the start.
- Traffic: `scripts/replay.py` run **inside the cluster**, in a throwaway pod in the
  monitor's image, against `http://api:8000`, so each request (a new connection) is
  spread over the pods by kube-proxy. Through a port-forward it would all go to one pod.
  2 requests a second of 25 blocks each (50 blocks/s), from the held-out split.
- Steps: 25% → analysis → 50% → analysis → 100%. Each analysis: 2 measurements a minute
  apart after 3 minutes, over 3-minute windows: 5xx rate < 1%, p95 `/detect` latency
  < 250 ms (≤ 50 groups), canary/stable anomaly rate within ⅓–3×, canary minus stable
  unknown-line rate ≤ 0.005; NaN (too little traffic) is inconclusive.

With 2 replicas, "25%" was 1 canary pod next to 2 stable ones (about 33% of the traffic)
and "50%" 1 and 1. Over test 1's replay, 628 requests went to v6 and 972 to v7.

## Results

| # | Test | Expected | Observed |
|---|---|---|---|
| 1 | Good change: `propose_model.sh 7 --env kind` (v6 → v7), pushed 10:14:06 | 25 → 50 → 100 with the analysis passing; `champion` → v7 after | canary pod 10:14:10; 25% 10:14:21; analysis 1 **Successful** 10:18:29; 50%; analysis 2 **Successful** 10:22:27; **Healthy** 10:22:38 (8 min 32 s). Reconciler: "skipped: a canary is in progress" during it; **`champion` → v7 (previous_champion: 6)** at 10:24:04, then "nothing" (idempotent). Replay: 1,600 requests, **0 failed** |
| 2 | Abort by the analysis: v8 pinned **with a test-only p95 limit of 1 ms** (`canary.analysis.p95LatencySeconds: 0.001` on the test branch only), pushed 10:27:29 | the analysis fails; Degraded; traffic back on stable; `champion` unchanged | 25% 10:27:51; **aborted 10:30:44** (3 min 15 s): "Metric p95-latency assessed Failed" (46 ms against 1 ms; the other three passed). **Degraded**; `api-stable` and `api-canary` both selected the v7 pods and both reported v7; **`champion` stayed v7**; Argo CD Synced/Degraded. **One request was refused** at the abort (below) |
| 3 | No traffic: v8 pinned with the normal limits, no replay, pushed 10:31:50 | inconclusive; the rollout pauses | 25% 10:32:12; **Paused, `InconclusiveAnalysisRun`** at 10:35:06: all four metrics **NaN, Inconclusive**. Resumed by hand (the runbook's two patches) with replay running, 10:35:16: analysis **Successful** 10:39:17, 50%, **Successful** 10:43:28, **Healthy** 10:43:31; `champion` → v8 (previous 7, `challenger` cleared) at 10:44:04. Replay: 1,600 requests, **0 failed** |
| 4 | `git revert` | back to the previous version | **After the abort** (revert of test 2's commit, 10:31:34): Healthy on v7 at 10:31:39, no new canary. **After a full promotion** (revert of test 3's v8 pin, 10:44:13): a canary back to v7, both analyses **Successful**, **Healthy** 10:52:37 (8 min 24 s); `champion` → **v7 (previous_champion: 8)** at 10:54:04. Replay: 951 requests, **0 failed** |
| 5 | The reconciler moves `champion` only after full promotion | never during a canary or after an abort | every run during a canary: "skipped: a canary is in progress (stable vX, canary vY)"; after the abort: no change; after each full promotion, the next run (≤ 2 min): v7, v8, v7, each with `previous_champion` |

Analysis values measured (identical models): error rate 0; p95 43-47 ms; anomaly-rate
ratio 0.56-1.35; unknown-line difference about 0.

## Findings

- **One request refused at the abort (test 2).** With `trafficRouting: none`, Argo
  Rollouts scales the canary down at once on an abort, and kube-proxy still sent one new
  connection to it ("Connection refused"; `replay.py` stops at its first failure).
  Fixed after the tests: the API pods sleep 5 s in `preStop`, so they keep serving
  while the endpoints drop them. (With an ALB, the weights move first and the canary
  pods stay 30 s.) The promotions and the rollback lost no request.
- **A version that didn't pass the gates can't be the "bad model".** The API refuses to
  load a version whose run has `gate_result` other than `pass`, so
  `scripts/demo_bad_model.py`'s copy (threshold halved, `gate_result: bypassed-demo`)
  never gets ready, and the rollout aborts at its progress deadline (10 minutes), not
  through the analysis. That is why test 2 used a test-only limit.
- The rollout lasted about 8.5 minutes; the reconciler followed within 1.5 minutes.
