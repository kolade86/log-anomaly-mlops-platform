# Stage 7 evidence: monitoring (local), 10 December 2026

Prediction capture, the monitor (data quality, Evidently drift, live quality per version),
Prometheus, Alertmanager and Grafana, all in Docker Compose. Every check below ran against
the running stack: the API served v6 (champion) on port 8000, and in scenario 2 also v7
(challenger) on 8001 (`--profile compare`). No model was promoted and no alias changed.

The numbers come from the Prometheus HTTP API, the alert states from the Prometheus and
Alertmanager APIs, and the deliveries from the monitor's webhook receiver (`GET /alerts`).
Times are UTC. The incident traffic is simulated, as `scripts/replay.py` says on every run.

| # | Scenario | Expected | Observed |
|---|---|---|---|
| 1 | Baseline: 10,000 held-out blocks to v6 | live F1 close to the benchmark, drift low, unknown rate about 0, no alerts | Live F1 **0.737** (P 0.617, R 0.916, FPR 0.97 %), benchmark 0.536, so the ratio is **1.375**. Drift share **0.152** (7 of 46 features), unknown rate **0**, error rate 0, p95 49 ms. **No alerts.** The ratio is above 1 because the first held-out blocks are an easier sample (see below). |
| 2 | 5,000 blocks each to v6 (8000) and v7 (8001) | quality, latency and anomaly rate for both versions | Same blocks, identical scores (all 5,000 match; v7 is a retrain of the same data and code): F1 **0.471** from each. In Prometheus, side by side: live F1 v6 0.636 (15,000 groups, scenario 1 included), v7 0.471 (ratio 0.878); drift v6 0.152, v7 0.130; p95 49.4 ms and 49.0 ms; anomaly rate v6 2.15 %, v7 1.29 % (v6's 5-minute rate still includes scenario 1's traffic). No alerts. |
| 3 | `--corrupt-rate 0.3` (5,000 blocks), then clean traffic | UnknownLineRateHigh and FeatureDriftDetected fire, are delivered, then resolve | 30.2 % of lines unknown; drift share v6 **0.261** (12 features; v7, not sent this traffic, stayed 0.130). Both fired **21:11:33**, delivered 21:11:43. UnknownLineRateHigh resolved **21:15:03** (once the corrupt traffic, which ended 21:10:07, left the 5-minute rate), delivered 21:15:13. FeatureDriftDetected resolved **21:25:33** (once it left the 15-minute window), delivered 21:25:43; drift share back to 0.130. |
| 4 | 100 synthetic `k8s_live` groups (2,000 lines) | they show on the K8s row; drift and quality don't move | Between two monitor cycles, with the `hdfs_replay` window unchanged: `k8s_live` groups 0 → **100**, its unknown rate **1.0** (the HDFS parser knows no Kubernetes line). Every drift and quality value for v6 **identical** before and after (25,000 groups, F1 0.566002, drift share 0.130435, …). No alert: UnknownLineRateHigh watches `hdfs_replay` only. |
| 5 | `docker compose stop api` | ApiDown fires, is delivered, resolves on start | Stopped 21:12:42. ApiDown fired **21:13:56**, delivered 21:14:06. Started 21:14:30, ready (v6 loaded and checked) 21:14:42. Resolved **21:14:56**, delivered 21:15:06. |
| 6 | `docker compose stop objectstore` while replaying 12,000 blocks | every `/detect` 200, `capture_dropped_total` rises, CaptureFailing fires and resolves | **240 of 240 requests 200** (0 failed, p95 63 ms) through the outage, 21:35:00 → 21:37:03. `capture_dropped_total{reason="write_failed"}` 0 → **1,001** (22 failed batches). CaptureFailing fired **21:36:45**, delivered 21:36:55. Resolved **21:42:15** (5 minutes without a drop), delivered 21:42:25. MonitorStale didn't fire. |
| 7 | Memory and disk | recorded | Stage 7 adds about **1.37 GiB** of memory (monitor 1.01 GiB, Grafana 267 MiB, Prometheus 65 MiB, Alertmanager 23 MiB), plus api-v7 219 MiB with `--profile compare`. Disk: **2.67 GB** of images, about 96 MB of volumes, and 39 MB of capture for about 82,000 groups. |

All 8 deliveries the receiver logged (4 alerts × firing and resolved) are in
[receiver-deliveries.jsonl.txt](receiver-deliveries.jsonl.txt).

## Alert timeline

| Alert | Pending (first seen) | Firing (startsAt) | Delivered | Resolved (endsAt) | Delivered |
|---|---|---|---|---|---|
| UnknownLineRateHigh `{source="hdfs_replay"}` | 21:09:33 | 21:11:33 | 21:11:43 | 21:15:03 | 21:15:13 |
| FeatureDriftDetected `{model_version="6"}` | 21:09:33 | 21:11:33 | 21:11:43 | 21:25:33 | 21:25:43 |
| ApiDown `{job="api"}` | 21:12:58 | 21:13:56 | 21:14:06 | 21:14:56 | 21:15:06 |
| CaptureFailing `{job="api"}` | 21:35:51 | 21:36:45 | 21:36:55 | 21:42:15 | 21:42:25 |
| LiveQualityDegraded `{model_version="7"}` | 21:22:19 | never | | 21:23:19 (inactive) | |

The "for" durations account for the gap between pending and firing: 2 minutes for the two
data alerts, 1 minute for ApiDown and CaptureFailing. Alertmanager's `group_wait` of 10 s
accounts for most of the delivery delay. The full 10-second record is in
[alert-timeline.txt](alert-timeline.txt).

## Notes

- **The baseline ratio is 1.375, not about 1.** The benchmark (0.536) is v6's F1 on the
  whole held-out set; the first 10,000 held-out blocks are easier (F1 0.737). Later
  blocks score lower (5,000 blocks from 10,000: 0.471; 25,000 from 30,000: 0.566), and the
  ratio moved with them, never below 0.95 for v6. Live quality is a property of the
  traffic as much as of the model, which is why it needs a minimum sample.
- **LiveQualityDegraded went pending for v7 once, legitimately.** As v7's 5,000 records
  aged out of the window, the remaining 3,050 (127 anomalies) scored F1 0.346, a ratio of
  0.65, above both minimums (1,000 groups, 20 anomalies). It cleared a minute later, when
  those records left, well inside the alert's 5-minute "for". At an anomaly rate of about
  4 %, an F1 from 1,000 groups is noisy; the 5-minute "for" is what keeps this from paging.
- **Drift on clean traffic is about 0.13 to 0.15, not 0.** The held-out period differs from
  the training period (block size, `n_lines`, and templates E5 to E8). The alert threshold
  (share above 0.2, with PSI above 0.1 per feature) sits above that baseline and below the
  0.26 of 30 % corruption.
- **Scenario 5 overlapped the end of scenario 3.** The API stop cut the first clean replay
  short (at 21:12:40); a second clean replay (21:14:50 to 21:23:15) provided the clean
  traffic. UnknownLineRateHigh's resolution time is set by its 5-minute rate, so the
  overlap didn't change it.
- **A bug found in scenario 4 and fixed:** the API's per-source counters appeared only on a
  source's first request, already at its value, so Prometheus read a rate of 0/0 for
  `k8s_live` (NaN on the dashboard). They are now created at 0 for both sources when the
  model loads. After the API was rebuilt (21:33), `k8s_live` traffic shows an unknown-line
  rate of 1 ([04-k8s-live.txt](04-k8s-live.txt), last part). Scenario 6 ran on the fixed
  image.
- **Capture's cost to serving:** the first version of capture raised p95 from 60 to 167 ms
  (the background featurization competed for the GIL). Capture now parses in chunks and
  takes at most 25 % of a CPU: p95 66 ms against 59 ms with capture off
  ([capture-latency-ab.txt](capture-latency-ab.txt)).

## Files

| File | What |
|---|---|
| [01-baseline.txt](01-baseline.txt) | scenario 1: the replay summary, Prometheus, the monitor's cycle log line |
| [02-per-version.txt](02-per-version.txt) | scenario 2: both replays, both versions in Prometheus |
| [03-corruption.txt](03-corruption.txt) | scenario 3: corrupt and clean replays, Prometheus firing and resolved, the deliveries |
| [04-k8s-live.txt](04-k8s-live.txt) | scenario 4: before and after values, the K8s series, the counter fix |
| [05-api-down.txt](05-api-down.txt) | scenario 5: the stop and start times (the alert times are in the timeline) |
| [06-capture-outage.txt](06-capture-outage.txt) | scenario 6: the replay, the capture counters, two API log lines |
| [07-resources.txt](07-resources.txt) | memory per service, disk, the monitor image's contents, Trivy |
| [alert-timeline.txt](alert-timeline.txt) | every alert state change and delivery, and the key series each minute |
| [receiver-deliveries.jsonl.txt](receiver-deliveries.jsonl.txt) | the receiver's 8 deliveries |
| [capture-latency-ab.txt](capture-latency-ab.txt) | serving latency with capture off and on |
| [commands.txt](commands.txt) | the commands, to repeat the run |

## Next

- **Stage 8:** keep the monitor's window as arrays instead of Python dicts, to cut its
  memory (about 1 GiB here).
- **Stage 8:** run MLflow on Kubernetes with 1 or 2 server workers and without the job
  runner (2.77 GiB here, mostly its workers, job runner and huey consumers).
- **Stage 13:** recalibrate, on real traffic, the drift-share and live-quality thresholds
  and their minimum samples.
