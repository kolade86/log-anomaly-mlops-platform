# Service level objectives: the inference API

Two SLOs for `POST /detect`, measured by Prometheus from the API's own metrics.
They were written down in stage 7 (local); the canary analysis (stage 12) and
the error-budget burn-rate alert (stage 15) build on them. All PromQL below runs as-is against the local Prometheus
(http://127.0.0.1:9090). The thresholds the alerts use are in
`monitoring/prometheus/rules/thresholds.yml`.

| SLO | Objective | Window | Alert today |
|---|---|---|---|
| Availability | **99.5%** of `/detect` requests succeed (no 5xx) | 30 days | `ApiErrorBudgetBurn`: fast burn over 1 h and 5 min; `HighErrorRate`: over 5% 5xx for 5 min |
| Latency | **p95 under 250 ms** for requests of **50 groups or fewer** | 30 days | `LatencySLOBreach`: p95 over 250 ms for 5 min |

## Availability

**Good events:** `/detect` requests answered with anything but a 5xx. A 4xx
(an invalid or oversized request) is the client's error and counts as good. A
503 from an API that isn't ready counts as bad: the caller got no score.

**Measure:**

```promql
# the share of good requests over the SLO window (here 30 days)
1 - (
  sum(increase(log_anomaly_http_requests_total{route="/detect", status=~"5.."}[30d]))
  /
  sum(increase(log_anomaly_http_requests_total{route="/detect"}[30d]))
)
```

The short-window error rate, per model version, is the recording rule
`log_anomaly:detect_errors:ratio_rate5m` (`monitoring/prometheus/rules/recording.yml`).

**Error budget:** 0.5% of requests, about 3.6 hours of total outage in 30 days.

**Burn-rate alert:** `ApiErrorBudgetBurn` (critical) fires when the service's error
rate is over **14.4 times the budget** (14.4 x 0.5% = 7.2%) both over **1 hour** and
over **5 minutes**, for 2 minutes. At that rate the 30-day budget lasts about 2
days. The 1-hour window ignores short spikes; the 5-minute window makes the alert
clear soon after the errors stop. It reads the recording rules
`service:log_anomaly_detect_errors:ratio_rate1h` and `..._rate5m` (every model
version together), and its constants are in `thresholds.yml`.

**Not covered by the counter:** an API that is down records no requests at
all. `ApiDown` (`up == 0` for 1 minute) covers that case. From stage 8 on, the
ingress or load balancer's own request counts can be added as a second source.

## Latency

**Good events:** `/detect` requests of at most 50 groups that are scored in
250 ms or less. The time is measured in the endpoint, from the start of
scoring to the response (`log_anomaly_detect_duration_seconds`, 200s only),
with label `size="le_50"` for requests of at most 50 groups. Bigger requests
(up to the 500-group limit) are measured too (`size="gt_50"`), but they aren't
in the SLO: their latency grows with their size.

**Measure:**

```promql
# p95 over 5 minutes, per model version (the recording rule the alert uses)
histogram_quantile(0.95,
  sum by (le, model_version) (
    rate(log_anomaly_detect_duration_seconds_bucket{size="le_50"}[5m])))

# the share of good requests over the SLO window: those under 250 ms
# (0.25 is a histogram bucket boundary, so this is exact)
sum(increase(log_anomaly_detect_duration_seconds_bucket{size="le_50", le="0.25"}[30d]))
/
sum(increase(log_anomaly_detect_duration_seconds_count{size="le_50"}[30d]))
```

The objective then reads as "at least 95% of small requests are good".

**Locally (stage 7):** replaying 50 blocks per request (about 670 lines) gives
p50 about 40 ms and p95 about 65 ms, with prediction capture on
(`docs/results/2026-12-10-stage7-monitoring/`).

## What these SLOs are not

- **Model quality isn't an SLO here.** Live precision, recall and F1 on the
  labelled `hdfs_replay` traffic are watched by the monitor and
  `LiveQualityDegraded` (F1 below 0.8 × the version's benchmark), but they
  depend on labels and sample sizes, not on the service.
- **`k8s_live` counts toward both SLOs** (it is real traffic to the service),
  but never toward model quality or drift.
