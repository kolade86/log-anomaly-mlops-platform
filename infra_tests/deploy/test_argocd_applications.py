"""The Argo CD Applications: what CI builds, and nothing else.

The rule: Argo CD deploys what CI builds (log-anomaly, mlflow, airflow); the bootstrap
(Terraform on EKS, scripts/kind_up.sh on kind) installs everything else, the namespaces
and these Applications included. Renders deploy/argocd/applications for kind and EKS, and
every Application's sources as Argo CD would (scripts/check_budget.py; network for the
pinned Airflow chart). Needs helm: the tests workflow installs it; skipped
locally without it. Run by the tests workflow (deploy job)."""

import functools
import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
APPS = {"log-anomaly", "mlflow", "airflow"}

if shutil.which("helm") is None and not os.environ.get("CI"):
    pytest.skip("helm is not installed (CI always runs this)", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("check_budget", ROOT / "scripts/check_budget.py")
budget = importlib.util.module_from_spec(_spec)
sys.modules["check_budget"] = budget  # its dataclasses look the module up
_spec.loader.exec_module(budget)


@functools.cache
def applications(env: str) -> dict[str, dict]:
    return {a["metadata"]["name"]: a for a in budget.applications(env)}


@functools.cache
def resources(env: str) -> dict[str, list[dict]]:
    """Each Application's rendered resources, by Application."""
    return {name: budget.render_application(a) for name, a in applications(env).items()}


def keys_in(obj) -> list[str]:
    if isinstance(obj, dict):
        return [*obj, *(k for v in obj.values() for k in keys_in(v))]
    if isinstance(obj, list):
        return [k for v in obj for k in keys_in(v)]
    return []


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_three_applications_automated_with_prune_and_self_heal(env):
    apps = applications(env)
    assert set(apps) == APPS
    for name, app in apps.items():
        policy = app["spec"]["syncPolicy"]
        assert policy["automated"] == {"prune": True, "selfHeal": True}, name
        # the bootstrap owns the namespaces
        assert "CreateNamespace=false" in policy["syncOptions"], name
        assert "CreateNamespace=true" not in policy["syncOptions"], name
        assert "argocd.argoproj.io/sync-wave" not in (app["metadata"].get("annotations") or {})


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_the_bootstrap_creates_every_namespace_the_applications_use(env):
    base = yaml.safe_load((ROOT / "deploy/charts/platform-base/values.yaml").read_text())
    namespaces = set(base["namespaces"])
    for name, app in applications(env).items():
        assert app["spec"]["destination"]["namespace"] in namespaces, name
        for d in resources(env)[name]:
            ns = d.get("metadata", {}).get("namespace")
            assert ns is None or ns in namespaces, (name, d["kind"], ns)
            assert d.get("kind") != "Namespace", (name, d["metadata"]["name"])


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_no_application_installs_crds(env):
    """CRDs come with the add-ons (Helm, from the bootstrap): no Application needs
    ServerSideApply (large CRDs exceed client-side apply's 256 KiB annotation)."""
    for name, docs in resources(env).items():
        crds = [d["metadata"]["name"] for d in docs if d.get("kind") == "CustomResourceDefinition"]
        assert not crds, (name, crds)
        assert (
            "ServerSideApply=true"
            not in applications(env)[name]["spec"]["syncPolicy"]["syncOptions"]
        )


def test_terraform_gives_the_applications_no_image_tag():
    for name, app in applications("eks").items():
        for src in app["spec"].get("sources") or [app["spec"]["source"]]:
            inline = (src.get("helm") or {}).get("valuesObject") or {}
            assert not [k for k in keys_in(inline) if "tag" in k.lower()], (name, inline)


def test_eks_images_come_from_ecr_with_the_tag_git_names():
    tags = set()
    for docs in resources("eks").values():
        for d in docs:
            if d.get("kind") not in ("Deployment", "StatefulSet", "Job", "Rollout", "CronJob"):
                continue
            spec = d["spec"]["jobTemplate"]["spec"] if d["kind"] == "CronJob" else d["spec"]
            for c in spec["template"]["spec"]["containers"]:
                if "/log-anomaly/" in c["image"]:
                    assert c["image"].startswith(budget.EKS_FACTS["ecrRegistry"]), c["image"]
                    tags.add(c["image"].rsplit(":", 1)[1])
    assert len(tags) == 1, tags  # the one tag in values-eks.yaml / eks.yaml


def test_the_eks_secrets_come_with_their_applications():
    by_app = {
        name: sorted(d["metadata"]["name"] for d in docs if d.get("kind") == "ExternalSecret")
        for name, docs in resources("eks").items()
    }
    assert by_app == {
        "log-anomaly": [],  # S3 through Pod Identity: no Secret
        "mlflow": ["db-app-passwords", "mlflow", "rds-master"],
        "airflow": ["airflow-admin", "airflow-api-secret-key", "airflow-fernet-key",
                    "airflow-jwt-secret", "airflow-metadata"],
    }  # fmt: skip
    # kind: no ESO; scripts/kind_up.sh creates the Secrets from .env
    for docs in resources("kind").values():
        assert not [d for d in docs if d.get("kind") == "ExternalSecret"]


@pytest.mark.parametrize("alb", [False, True])
def test_the_alb_routing_comes_only_with_terraforms_enable_alb(alb):
    facts = {k: v for k, v in budget.EKS_FACTS.items() if alb or k != "alb"}
    args = ["applications", "deploy/argocd/applications", "-n", "argocd", "--set", "env=eks",
            "--set", "repoURL=https://example.invalid/repo.git",
            "--set-json", f"facts={json.dumps(facts)}"]  # fmt: skip
    apps = [d for d in budget.helm_template(args) if d.get("kind") == "Application"]
    (app,) = [d for d in apps if d["metadata"]["name"] == "log-anomaly"]
    inline = app["spec"]["sources"][0]["helm"].get("valuesObject") or {}
    if alb:
        cidrs = facts["alb"]["inboundCidrs"]
        assert inline["canary"] == {"trafficRouting": "alb", "alb": {"inboundCidrs": cidrs}}
    else:
        assert "canary" not in inline  # values-eks.yaml: trafficRouting none
