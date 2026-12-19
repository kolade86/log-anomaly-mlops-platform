"""The API's canary (stage 12): an Argo Rollouts Rollout with an analysis between steps,
split by replica count (kind and EKS: no load balancer), and the champion reconciler.
Renders the log-anomaly chart with helm (no cluster)."""

import functools
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
CHART = ROOT / "deploy/charts/log-anomaly"

if shutil.which("helm") is None and not os.environ.get("CI"):
    pytest.skip("helm is not installed (CI always runs this)", allow_module_level=True)


def helm(env: str, *extra: str) -> subprocess.CompletedProcess:
    args = ["helm", "template", "log-anomaly", str(CHART), "-n", "log-anomaly",
            "-f", str(CHART / f"values-{env}.yaml"),
            "--set", "api.modelVersion=3", *extra]  # fmt: skip
    if env == "eks":
        args += ["--set", "imageRegistry=registry.example/"]
    return subprocess.run(args, capture_output=True, text=True, encoding="utf-8")


@functools.cache
def render(env: str) -> dict[tuple[str, str], dict]:
    r = helm(env)
    assert r.returncode == 0, r.stderr
    docs = [d for d in yaml.safe_load_all(r.stdout) if isinstance(d, dict)]
    return {(d["kind"], d["metadata"]["name"]): d for d in docs}


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_api_is_a_rollout_with_analysis_between_the_steps(env):
    docs = render(env)
    assert ("Deployment", "api") not in docs
    ro = docs[("Rollout", "api")]["spec"]
    assert "replicas" not in ro  # the HPA owns the count (test_the_api_autoscales_...)
    assert ro["progressDeadlineAbort"] is True
    canary = ro["strategy"]["canary"]
    assert (canary["stableService"], canary["canaryService"]) == ("api-stable", "api-canary")
    steps = canary["steps"]
    assert [s.get("setWeight") for s in steps[::2]] == [25, 50]
    for s in steps[1::2]:
        a = s["analysis"]
        assert a["templates"] == [{"templateName": "api-canary"}]
        assert {x["name"]: x["valueFrom"]["podTemplateHashValue"] for x in a["args"]} == {
            "canary-hash": "Latest", "stable-hash": "Stable"}  # fmt: skip
    # the probes stay
    c = ro["template"]["spec"]["containers"][0]
    assert c["readinessProbe"]["httpGet"]["path"] == "/health/ready"
    # a pod being removed keeps serving while the endpoints drop it
    assert c["lifecycle"]["preStop"] == {"sleep": {"seconds": 5}}
    assert ro["template"]["spec"]["terminationGracePeriodSeconds"] > 5


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_canary_splits_by_replica_count_without_a_load_balancer(env):
    docs = render(env)
    assert "trafficRouting" not in docs[("Rollout", "api")]["spec"]["strategy"]["canary"]
    assert not [k for k in docs if k[0] == "Ingress"]


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_stable_and_canary_services_select_the_api_pods(env):
    docs = render(env)
    for name in ("api", "api-stable", "api-canary"):
        svc = docs[("Service", name)]
        assert svc["spec"]["selector"] == {"app.kubernetes.io/name": "api"}, name
    # the ServiceMonitor keeps scraping only the `api` Service, with the pod's hash
    sm = docs[("ServiceMonitor", "api")]["spec"]
    assert sm["selector"]["matchLabels"] == {"app.kubernetes.io/name": "api"}
    assert sm["podTargetLabels"] == ["rollouts-pod-template-hash"]


def _metrics() -> dict[str, dict]:
    t = render("kind")[("AnalysisTemplate", "api-canary")]["spec"]
    assert {a["name"] for a in t["args"]} == {"canary-hash", "stable-hash"}
    return {m["name"]: m for m in t["metrics"]}


def test_the_analysis_checks_errors_latency_anomaly_rate_and_unknown_lines():
    metrics = _metrics()
    assert set(metrics) == {"error-rate", "p95-latency", "anomaly-rate-ratio", "unknown-line-rate"}
    for name, m in metrics.items():
        q = m["provider"]["prometheus"]["query"]
        # the canary's pods only, by their hash (and the stable's where it compares)
        assert 'rollouts_pod_template_hash="{{args.canary-hash}}"' in q, name
        # no traffic, no verdict: too few samples give NaN, and NaN is neither a
        # success nor a failure (Inconclusive: the rollout pauses)
        assert "or on() (vector(0) / 0)" in q, name
        assert m["successCondition"].startswith("!isNaN(result[0]) && "), name
        assert m["failureCondition"].startswith("!isNaN(result[0]) && "), name
        assert "inconclusiveLimit" not in m or m["inconclusiveLimit"] == 0, name


def test_the_limits():
    m = _metrics()
    assert "result[0] < 0.01" in m["error-rate"]["successCondition"]
    assert "result[0] < 0.25" in m["p95-latency"]["successCondition"]
    assert 'size="le_50"' in m["p95-latency"]["provider"]["prometheus"]["query"]
    assert m["anomaly-rate-ratio"]["successCondition"] == (
        "!isNaN(result[0]) && result[0] >= 1.0 / 3 && result[0] <= 3"
    )
    q = m["anomaly-rate-ratio"]["provider"]["prometheus"]["query"]
    assert 'rollouts_pod_template_hash="{{args.stable-hash}}"' in q
    assert q.count(">= 1500") == 2 and ">= 5" in q  # groups on each side, stable anomalies
    assert "result[0] <= 0.005" in m["unknown-line-rate"]["successCondition"]


def test_minimum_requests_guard_every_metric():
    for name, m in _metrics().items():
        q = m["provider"]["prometheus"]["query"]
        assert re.search(r"and on\(\) \(.*\) >= \d+\)", q), name


def test_the_model_version_label_count_stays_small():
    """model_version is on the API's model metrics already; the canary adds no label
    there (the pod hash is a target label: one series per pod, as before)."""
    metrics = (ROOT / "src/log_anomaly/api/metrics.py").read_text()
    assert "rollouts" not in metrics and "pod_template_hash" not in metrics


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_reconciler_runs_every_2_minutes_without_kubernetes_access(env):
    cj = render(env)[("CronJob", "reconcile-champion")]["spec"]
    assert cj["schedule"] == "*/2 * * * *" and cj["concurrencyPolicy"] == "Forbid"
    pod = cj["jobTemplate"]["spec"]["template"]["spec"]
    assert pod["automountServiceAccountToken"] is False
    (c,) = pod["containers"]
    assert c["command"] == ["python", "-m", "log_anomaly.registry.reconcile"]
    assert "/log-anomaly/monitor:" in c["image"] or c["image"].startswith("log-anomaly/monitor:")
    env_vars = {e["name"]: e["value"] for e in c["env"]}
    assert env_vars["STABLE_URL"] == "http://api-stable:8000"
    assert env_vars["CANARY_URL"] == "http://api-canary:8000"
    assert "MLFLOW_TRACKING_URI" in env_vars


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_api_autoscales_on_cpu_between_2_and_4_pods(env):
    hpa = render(env)[("HorizontalPodAutoscaler", "api")]["spec"]
    assert hpa["scaleTargetRef"] == {"apiVersion": "argoproj.io/v1alpha1", "kind": "Rollout",
                                     "name": "api"}  # fmt: skip
    assert (hpa["minReplicas"], hpa["maxReplicas"]) == (2, 4)
    assert hpa["metrics"] == [{"type": "Resource", "resource": {
        "name": "cpu", "target": {"type": "Utilization", "averageUtilization": 70}}}]  # fmt: skip


def test_without_autoscaling_or_a_model_the_rollout_sets_its_own_replicas():
    off = helm("kind", "--set", "api.autoscaling.enabled=false")
    assert off.returncode == 0, off.stderr
    docs = [d for d in yaml.safe_load_all(off.stdout) if isinstance(d, dict)]
    assert not [d for d in docs if d["kind"] == "HorizontalPodAutoscaler"]
    assert next(d for d in docs if d["kind"] == "Rollout")["spec"]["replicas"] == 2
    # no model pinned (a new account): no pods, and no HPA to scale them back up
    none = helm("kind", "--set", "api.modelVersion=")
    docs = [d for d in yaml.safe_load_all(none.stdout) if isinstance(d, dict)]
    assert not [d for d in docs if d["kind"] == "HorizontalPodAutoscaler"]
    assert next(d for d in docs if d["kind"] == "Rollout")["spec"]["replicas"] == 0


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_monitor_caps_its_window_records(env):
    monitor = render(env)[("Deployment", "monitor")]["spec"]["template"]["spec"]
    env_vars = {e["name"]: e.get("value") for e in monitor["containers"][0]["env"]}
    assert env_vars["MAX_WINDOW_RECORDS"] == "50000"  # under the 1Gi limit at stage 15's load
