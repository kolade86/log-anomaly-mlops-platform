"""The charts and values for kind and EKS agree with each other (no cluster, no helm).
Run by the tests workflow (deploy job)."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
ACCOUNT_ID = re.compile(r"(?<![0-9a-f])[0-9]{12}(?![0-9a-f])")  # not inside a digest
ARN_WITH_ACCOUNT = re.compile(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:[0-9]")
LOCAL_ONLY = ("backend.hcl", "terraform.tfvars")  # gitignored: they name the account on purpose


def assert_no_account_ids(paths):
    for path in paths:
        if ".terraform" in path.parts or path.name == ".terraform.lock.hcl":
            continue
        if path.name in LOCAL_ONLY or path.suffix == ".tfvars":
            continue
        if path.name.endswith(".tftest.hcl"):
            continue  # mocked IDs (123456789012), on purpose
        text = path.read_text()
        assert not ACCOUNT_ID.search(text), path
        assert not ARN_WITH_ACCOUNT.search(text), path


def test_every_chart_has_eks_values():
    for chart in ("platform-base", "mlflow", "log-anomaly"):
        for env in ("kind", "eks"):
            assert (ROOT / f"deploy/charts/{chart}/values-{env}.yaml").is_file(), (chart, env)
    for app in ("airflow", "argo-rollouts", "kube-prometheus-stack"):
        for f in ("values.yaml", "kind.yaml", "eks.yaml"):
            assert (ROOT / f"deploy/values/{app}/{f}").is_file(), f"{app}/{f}"
    for f in ("values.yaml", "eks.yaml"):  # ESO: EKS only (kind has no Secrets Manager)
        assert (ROOT / f"deploy/values/external-secrets/{f}").is_file(), f
    # every add-on in deploy/addons.yaml has its values
    for name in yaml.safe_load((ROOT / "deploy/addons.yaml").read_text()):
        assert (ROOT / f"deploy/values/{name}/values.yaml").is_file(), name


EKS_TAGGED = [
    ROOT / "deploy/charts/log-anomaly/values-eks.yaml",
    ROOT / "deploy/charts/mlflow/values-eks.yaml",
    ROOT / "deploy/values/airflow/eks.yaml",
]


def test_every_eks_image_tag_is_in_git_and_the_same_commit():
    # scripts/set_image_tag.sh writes them; Terraform never passes one
    tags = []
    for path in EKS_TAGGED:
        tags += re.findall(r'"([0-9a-f]{7,40})"\s*# eks-image-tag', path.read_text())
    assert len(tags) == 4, tags  # log-anomaly, mlflow, airflow and the task pods
    assert len(set(tags)) == 1, tags
    script = (ROOT / "scripts/set_image_tag.sh").read_text()
    for path in EKS_TAGGED:
        assert path.relative_to(ROOT).as_posix() in script


def test_no_app_of_apps_and_no_sync_waves():
    assert not (ROOT / "deploy/argocd/apps").exists()
    assert not (ROOT / "deploy/argocd/root").exists()
    for path in [*(ROOT / "deploy").rglob("*.yaml"), *(ROOT / "deploy").rglob("*.tpl")]:
        assert "sync-wave" not in path.read_text(), path


def test_task_pods_get_no_database_credentials_on_eks():
    shared = yaml.safe_load((ROOT / "deploy/values/airflow/values.yaml").read_text())
    template = shared["podTemplate"]
    assert "secretKeyRef" not in template.split("{{- if")[0]
    assert "unused.invalid" in template  # a dummy URL: task pods never reach the database
    eks = yaml.safe_load((ROOT / "deploy/values/airflow/eks.yaml").read_text())
    assert [s["envName"] for s in eks.get("secret", [])] == [
        "AIRFLOW__DATABASE__SQL_ALCHEMY_CONN_ASYNC"
    ]


def test_eks_uses_no_volumes_and_no_object_store_keys():
    kps = yaml.safe_load((ROOT / "deploy/values/kube-prometheus-stack/eks.yaml").read_text())
    assert "emptyDir" in kps["prometheus"]["prometheusSpec"]["storageSpec"]
    shared = yaml.safe_load((ROOT / "deploy/values/kube-prometheus-stack/values.yaml").read_text())
    assert shared["grafana"]["persistence"]["enabled"] is False
    apps = yaml.safe_load((ROOT / "deploy/charts/log-anomaly/values-eks.yaml").read_text())
    assert apps["s3EndpointUrl"] == "" and apps["objectstoreSecretName"] == ""
    mlflow = yaml.safe_load((ROOT / "deploy/charts/mlflow/values-eks.yaml").read_text())
    assert mlflow["s3EndpointUrl"] == ""
    airflow = yaml.safe_load((ROOT / "deploy/values/airflow/eks.yaml").read_text())
    assert airflow["config"]["logging"]["remote_logging"] == "True"
    assert airflow["config"]["kubernetes_executor"]["delete_worker_pods"] == "True"


def test_nothing_account_specific_in_deploy():
    deploy = ROOT / "deploy"
    assert_no_account_ids([*deploy.rglob("*.yaml"), *(ROOT / "monitoring").rglob("*.yml")])
