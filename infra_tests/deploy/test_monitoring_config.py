"""The monitoring configuration, checked without Docker: dashboards, rules, Alertmanager.

(CI also runs promtool check config / check rules / test rules and amtool
check-config in their own images.)"""

import json
import re
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]

MON = ROOT / "monitoring"
DASHBOARDS = sorted((MON / "grafana" / "dashboards").glob("*.json"))


def provisioned_uid() -> str:
    conf = yaml.safe_load((MON / "grafana/provisioning/datasources/prometheus.yml").read_text())
    (ds,) = conf["datasources"]
    return ds["uid"]


def rule_names() -> set[str]:
    names = set()
    for path in (MON / "prometheus" / "rules").glob("*.yml"):
        for group in yaml.safe_load(path.read_text())["groups"]:
            names |= {r.get("record") or r.get("alert") for r in group["rules"]}
    return names


def panels(dashboard: dict):
    for p in dashboard["panels"]:
        yield p
        yield from p.get("panels", [])


def test_there_are_two_dashboards():
    assert [p.name for p in DASHBOARDS] == ["model.json", "service.json"]


@pytest.mark.parametrize("path", DASHBOARDS, ids=lambda p: p.name)
def test_dashboards_use_the_provisioned_datasource_and_known_rules(path):
    dashboard = json.loads(path.read_text(encoding="utf-8"))
    uid, known = provisioned_uid(), rule_names()
    ids = [p["id"] for p in panels(dashboard)]
    assert len(ids) == len(set(ids))
    for p in panels(dashboard):
        if p["type"] in ("row", "text"):
            continue
        assert p["datasource"]["uid"] == uid, p["title"]
        for t in p["targets"]:
            assert t["datasource"]["uid"] == uid
            for name in re.findall(r"\b((?:log_anomaly|threshold):[a-z0-9_:]+)", t["expr"]):
                assert name in known, f"{p['title']}: {name} isn't a recording rule"


def test_the_model_dashboard_keeps_k8s_live_in_its_own_row():
    dashboard = json.loads((MON / "grafana/dashboards/model.json").read_text(encoding="utf-8"))
    row, seen = None, {}
    for p in dashboard["panels"]:
        if p["type"] == "row":
            row = p["title"]
            continue
        for t in p.get("targets", []):
            seen.setdefault(row, []).append(t["expr"])
    k8s_rows = {r for r, exprs in seen.items() if any("k8s_live" in e for e in exprs)}
    assert k8s_rows == {"K8s live (integration only)"}
    for r, exprs in seen.items():
        if r and (r.startswith("Drift") or r.startswith("Live quality")):
            assert all("monitor_" in e or "threshold:" in e for e in exprs)


def test_every_alert_has_severity_summary_and_description():
    alerts = []
    for group in yaml.safe_load((MON / "prometheus/rules/alerts.yml").read_text())["groups"]:
        alerts += [r for r in group["rules"] if "alert" in r]
    names = {a["alert"] for a in alerts}
    assert names == {
        "ApiDown", "ApiNotReady", "HighErrorRate", "ApiErrorBudgetBurn", "LatencySLOBreach",
        "UnknownLineRateHigh",
        "FeatureDriftDetected", "LiveQualityDegraded", "CaptureFailing", "MonitorStale",
    }  # fmt: skip
    for a in alerts:
        assert a["labels"]["severity"] in ("critical", "warning")
        assert a["annotations"]["summary"] and a["annotations"]["description"]


def test_alertmanager_sends_everything_to_the_monitor_webhook():
    conf = yaml.safe_load((MON / "alertmanager/alertmanager.yml").read_text())
    (receiver,) = conf["receivers"]
    assert conf["route"]["receiver"] == receiver["name"]
    (hook,) = receiver["webhook_configs"]
    assert hook["url"] == "http://monitor:8080/alerts" and hook["send_resolved"] is True


def test_compose_publishes_only_on_loopback_and_pins_images():
    compose = yaml.safe_load((ROOT / "compose.yaml").read_text())
    for name, service in compose["services"].items():
        for port in service.get("ports", []):
            assert str(port).startswith("127.0.0.1:"), (name, port)
        image = service.get("image", "")
        if "build" not in service:
            assert "@sha256:" in image or re.search(r":\d", image), (name, image)
    for name in ("prometheus", "alertmanager", "grafana"):
        assert "@sha256:" in compose["services"][name]["image"]
    assert compose["services"]["api-v7"]["profiles"] == ["compare"]


# --- kube-prometheus-stack (the cluster's Alertmanager, node and pod metrics) ----------

KPS = ROOT / "deploy/values/kube-prometheus-stack"


def kps(name: str) -> dict:
    return yaml.safe_load((KPS / name).read_text())


def test_kind_sends_every_alert_to_the_monitor_webhook():
    am = kps("values.yaml")["alertmanager"]["config"]
    assert am["route"]["receiver"] == "monitor-webhook"
    assert "severity" in am["route"]["group_by"]  # one severity per notification
    (silenced,) = am["route"]["routes"]
    assert silenced == {"receiver": "null", "matchers": ['alertname =~ "Watchdog|InfoInhibitor"']}
    (hook,) = [r for r in am["receivers"] if r["name"] == "monitor-webhook"][0]["webhook_configs"]
    assert hook["url"] == "http://monitor.log-anomaly.svc:8080/alerts" and hook["send_resolved"]


def test_eks_sends_every_alert_to_sns_and_to_the_monitor_webhook():
    values = kps("eks.yaml")
    am = values["alertmanager"]
    assert am["tplConfig"] is True  # Helm fills in Terraform's topic and region
    routes = am["config"]["route"]["routes"]
    assert routes[0]["receiver"] == "null"
    # info (e.g. CPUThrottlingHigh): the monitor only, and before SNS, so never email
    assert routes[1] == {"receiver": "monitor-webhook", "matchers": ['severity = "info"']}
    # every other alert: SNS (continue), then the webhook, with no matchers in between
    assert routes[2] == {"receiver": "sns", "continue": True}
    assert routes[3] == {"receiver": "monitor-webhook"}
    assert len(routes) == 4
    receivers = {r["name"]: r for r in am["config"]["receivers"]}
    assert set(receivers) == {"null", "monitor-webhook", "sns"}
    (sns,) = receivers["sns"]["sns_configs"]
    assert ".Values.alerting.snsTopicArn" in sns["topic_arn"] and "required" in sns["topic_arn"]
    assert set(sns["sigv4"]) == {"region"}  # the pod's role (Pod Identity): no keys
    assert ".Values.alerting.region" in sns["sigv4"]["region"]
    assert sns["subject"] == '{{`{{ template "sns.subject" . }}`}}' and sns["send_resolved"]
    # the severity leads the subject
    subject = am["templateFiles"]["sns.tmpl"].split("\n")[0]
    assert subject.startswith('{{ define "sns.subject" }}[{{ .CommonLabels.severity | toUpper }}]')
    # the ARN comes from Terraform, never Git
    assert values["alerting"] == {"snsTopicArn": "", "region": ""}


def test_node_exporter_on_every_node_and_kube_state_metrics_with_their_alerts():
    values = kps("values.yaml")
    assert values["nodeExporter"]["enabled"] and values["kubeStateMetrics"]["enabled"]
    tolerations = values["prometheus-node-exporter"]["tolerations"]
    assert {"operator": "Exists", "effect": "NoSchedule"} in tolerations  # the training node
    for component in ("prometheus-node-exporter", "kube-state-metrics"):
        res = values[component]["resources"]
        assert set(res["requests"]) == set(res["limits"]) == {"cpu", "memory"}, component
    rules = values["defaultRules"]["rules"]
    for group in ("node", "nodeExporterAlerting", "nodeExporterRecording", "kubeStateMetrics",
                  "kubernetesApps", "kubernetesResources", "kubernetesSystem"):  # fmt: skip
        assert rules[group] is True, group
    for env in ("kind.yaml", "eks.yaml"):  # nothing turns them off per environment
        text = (KPS / env).read_text()
        assert "nodeExporter" not in text and "kubeStateMetrics" not in text
        assert "defaultRules" not in text
