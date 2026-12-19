# Stage 15: reliability on kind (19 Dec 2026)

**Result:** under load from inside the cluster, the API's HPA scaled from 2 to 4 pods in
under a minute and back to 2 about 5 minutes after the load. There were 0 failed
requests, p95 stayed under the 250 ms SLO, and the burn-rate alert stayed inactive.
**One finding,** since fixed: the monitor (not the API) ran out of memory under this load.
With its window capped at 50,000 records, a second run of the same load kept it up, with
drift and live quality computed (see "Rerun with the monitor's window capped").

**Setup:**
- **Cluster:** kind (`scripts/kind_up.sh`, `TARGET_REVISION=feat/stage15-reliability`),
  4 platform nodes sized like t3.medium, model v6.
- **HPA:** on the `api` Rollout, CPU at 70% of the 250m request, 2 to 4 pods.
  metrics-server is kind's add-on.
- **Load:** the replay pod (`scripts/replay.py`, `--url http://api:8000`) ran **3 copies
  in parallel** for 6 minutes. Each copy looped over 12,000-block slices of held-out,
  50 blocks per request, `--rate 8`.

## Load (01:10:58 to 01:17:05 UTC)

| | Result | SLO |
|---|---|---|
| Requests | 7,200 (360,000 blocks), about 20 a second at peak | |
| Failed requests (client) | **0** | |
| 5xx rate (`service:...:ratio_rate5m`, max) | **0** | 99.5% succeed |
| p95, server (`log_anomaly:detect_latency_seconds_le50:p95_5m`, max) | **183 ms** | under 250 ms |
| p95, client (per replay run) | 111–216 ms | |
| `ApiErrorBudgetBurn` | never pending or firing | |
| `HighErrorRate`, `LatencySLOBreach` | never pending or firing | |

**At 4 pods the load was more than the HPA's target:**
- CPU stayed at 90–170% of the request.
- `KubeHpaMaxedOut` and `CPUThrottlingHigh` were pending; neither fired.
- The SLOs held, so 4 pods is enough for this load, with no headroom left.

## Scaling timeline (UTC)

| Time | Event |
|---|---|
| 01:09:00 | The Rollout is created at 1 pod; the HPA scales it to 2 ("below MinReplicas") within 15 s |
| 01:10:58 | Load starts (2 pods) |
| ~01:11:31 | HPA: new size 4 (CPU above target) |
| 01:11:51 | 4 pods ready |
| 01:17:05 | Load ends |
| 01:22:22 | HPA: new size 2 ("All metrics below target") |
| 01:22:30 | 2 pods |

- **Scale-up:** 33 s from the start of the load to the HPA's decision, 53 s until all 4
  pods were ready.
- **Scale-down:** 5 min 17 s after the load ended. That's the default 5-minute
  stabilization window, plus the HPA's 15-second sync.

## Alongside the canary

The HPA scales the Rollout (its scale subresource), never a ReplicaSet. During a canary,
Argo Rollouts splits whatever count the HPA sets by the step's weight. The Rollout's
manifest has no `replicas`, so the HPA and Argo CD never fight over it: Argo CD stayed
`Synced` through 2 → 4 → 2.

Checked here: the rendered chart (infra tests) and a live run with no canary in
progress. A canary under load wasn't run in this proof.

## Finding: the monitor ran out of memory under this load

In the first run, the monitor's pod (limit 1 GiB) was OOMKilled from about 01:16, and it
was still in CrashLoopBackOff at 01:24:
- **Cause:** its 15-minute window held the captured predictions for about 364,000
  blocks, far more than the replay traffic it's sized for.
- **Not affected:** the API and its SLOs.
- **Affected:** drift and live-quality numbers for that window.

**Measured** in the monitor image, one cycle over those 364,000 records:

| `MAX_WINDOW_RECORDS` | Peak after loading the window | Peak after the cycle | 1 GiB limit |
|---|---|---|---|
| 500,000 (the default, uncapped here) | 571 MB | 1,487 MB | OOMKilled (exit 137) |
| 50,000 | 568 MB | 646 MB | fits |
| 20,000 | 568 MB | 603 MB | fits |

**The fix:** `monitor.maxWindowRecords: 50000` in the chart's values, for kind and EKS
(`MAX_WINDOW_RECORDS`). It's the existing setting, which keeps the newest records. A
normal 15-minute window fits whole: the canary's replay, 2 requests a second of 25
blocks, is about 45,000 groups. A smaller cap saves little, because loading dominates.

**What the cap doesn't bound:** the cap applies after the window is loaded. The loader
caches every capture object in each hour the window touches, about 570 MB at this load,
so its memory still grows with traffic. Two things follow:
- A window that crosses an hour boundary loads both hours in full.
- Much more traffic than this load would need the loader itself capped (read only the
  window's newest objects), or more memory.

## Rerun with the monitor's window capped (02:16:01 to 02:22:08 UTC)

The same 3 copies for 6 minutes, on a fresh kind cluster with `MAX_WINDOW_RECORDS=50000`.
The run started after the hour boundary, so the monitor's window touched only this run's
hour.

| | First run | Rerun (capped) |
|---|---|---|
| Requests, failed | 7,200, 0 failed | 7,200, 0 failed |
| p95 server, max | 183 ms | 185 ms |
| p95 client, per replay run | 111–216 ms | 138–207 ms |
| 5xx rate, max | 0 | 0 |
| `ApiErrorBudgetBurn`, `HighErrorRate`, `LatencySLOBreach` | never pending or firing | never pending or firing |
| Scale-up (load start to 4 pods ready) | 53 s | under 53 s (4 ready by 02:16:54) |
| Scale-down (load end to 2 pods) | 5 min 17 s | about 5 min 26 s (02:27:34) |
| Monitor | OOMKilled from ~01:16 | **up, 0 restarts**, peak 783 MiB of 1 GiB |
| Drift, live quality | lost while it crashed | computed on 50,000 records every cycle (drift share 0.13, live F1 0.573–0.583), 0 cycle errors; `MonitorStale` never pending |

The monitor's 783 MiB in the pod is above the one-cycle measurement (646 MB): the
long-running process keeps its cache and doesn't give memory back between cycles. That
still leaves about 240 MiB of headroom at this load.
