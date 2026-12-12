"""The kind deployment's pins agree with the images they deploy (no cluster needed)."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
DOCKERFILE = ROOT / "docker/airflow/Dockerfile"
AIRFLOW_VALUES = ROOT / "deploy/values/airflow/values.yaml"  # shared by kind and EKS
AIRFLOW_KIND = ROOT / "deploy/values/airflow/kind.yaml"
TAGGED = [
    ROOT / "deploy/charts/log-anomaly/values-kind.yaml",
    ROOT / "deploy/charts/mlflow/values-kind.yaml",
    AIRFLOW_KIND,
]


def dockerfile_airflow_version() -> str:
    found = re.findall(r"^ARG AIRFLOW_VERSION=(\S+)$", DOCKERFILE.read_text(), re.M)
    assert len(found) == 1, "AIRFLOW_VERSION must be set once, at the top of the Dockerfile"
    return found[0]


def test_the_airflow_version_is_set_once_and_the_chart_runs_it():
    values = yaml.safe_load(AIRFLOW_VALUES.read_text())
    assert values["airflowVersion"] == dockerfile_airflow_version()


def test_both_airflow_images_are_built_from_that_one_version():
    text = DOCKERFILE.read_text()
    assert "FROM apache/airflow:${AIRFLOW_VERSION}-python${PYTHON_VERSION} AS airflow" in text
    assert '"apache-airflow==${AIRFLOW_VERSION}"' in text
    assert "constraints-${AIRFLOW_VERSION}/constraints-${PYTHON_VERSION}.txt" in text
    assert not re.search(r"apache-airflow==\d", text)  # no second, literal version


def test_the_task_pods_run_the_pipeline_image_on_the_training_node():
    values = yaml.safe_load(AIRFLOW_VALUES.read_text())
    kind = yaml.safe_load(AIRFLOW_KIND.read_text())
    assert kind["images"]["pod_template"]["repository"] == "log-anomaly/pipeline"
    executor = values["config"]["kubernetes_executor"]
    assert executor["worker_container_repository"] == "{{ .Values.images.pod_template.repository }}"
    assert executor["worker_container_tag"] == "{{ .Values.images.pod_template.tag }}"
    workers = values["workers"]["kubernetes"]
    assert workers["nodeSelector"] == {"pool": "training"}
    assert {"key": "pool", "operator": "Equal", "value": "training", "effect": "NoSchedule"} in (
        workers["tolerations"]
    )


def test_every_kind_image_tag_is_the_same_commit():
    tags = set()
    for path in TAGGED:
        tags |= set(re.findall(r'"([0-9a-f]{7,40})"\s*# kind-image-tag', path.read_text()))
    assert len(tags) == 1, tags
