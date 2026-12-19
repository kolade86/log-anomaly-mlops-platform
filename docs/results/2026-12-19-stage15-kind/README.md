# Stage 15: reliability on kind (19 Dec 2026)

**Result:** under load from inside the cluster, the API's HPA scaled from 2 to 4 pods in
under a minute and back to 2 about 5 minutes after the load. There were 0 failed
requests, p95 stayed under the 250 ms SLO, and the burn-rate alert stayed inactive.
**One finding:** the monitor (not the API) ran out of memory under this load.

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

## Finding: the monitor runs out of memory under this load

The monitor's pod (limit 1 GiB) was OOMKilled from about 01:16, and it was still in
CrashLoopBackOff at 01:24:
- **Cause:** its 15-minute window held the captured predictions for about 360,000
  blocks, far more than the replay traffic it's sized for.
- **Not affected:** the API and its SLOs.
- **Affected:** drift and live-quality numbers for that window. `MonitorStale` covers
  a monitor that stops completing cycles.
- **Next:** cap the monitor's window by record count (or sample it), or size its
  memory for the API's peak throughput.
