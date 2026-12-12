"""Every Argo CD Application that installs CRDs syncs them server-side.

Client-side apply stores the whole object in the last-applied-configuration annotation,
and annotations are capped at 256 KiB: large CRDs (ESO's SecretStore and
ClusterSecretStore, kube-prometheus-stack's, Argo Rollouts') then fail to apply and the
Application stays OutOfSync. ServerSideApply=true keeps no such annotation.

Renders the app of apps and every Application in it for kind and EKS, the same charts,
versions and values Argo CD uses (scripts/check_budget.py, network for the pinned
charts). Needs helm: the deploy-checks workflow installs it; skipped locally without it.
Run by the deploy-checks workflow."""

import importlib.util
import json
import os
import shutil
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[2]
SSA = "ServerSideApply=true"

if shutil.which("helm") is None and not os.environ.get("CI"):
    pytest.skip("helm is not installed (CI always runs this)", allow_module_level=True)

_spec = importlib.util.spec_from_file_location("check_budget", ROOT / "scripts/check_budget.py")
budget = importlib.util.module_from_spec(_spec)
sys.modules["check_budget"] = budget  # its dataclasses look the module up
_spec.loader.exec_module(budget)


def applications(env: str) -> dict[str, dict]:
    """The Applications the app of apps renders, by name."""
    args = ["root", "deploy/argocd/apps", "--set", f"env={env}",
            "--set", "repoURL=https://example.invalid/repo.git"]  # fmt: skip
    if env == "eks":
        args += ["--set-json", f"facts={json.dumps(budget.EKS_FACTS)}"]
    return {d["metadata"]["name"]: d for d in budget.helm_template(args)
            if d.get("kind") == "Application"}  # fmt: skip


def sync_options(app: dict) -> list[str]:
    return (app["spec"].get("syncPolicy") or {}).get("syncOptions", [])


def installs_crds(docs: list[dict]) -> bool:
    return any(d.get("kind") == "CustomResourceDefinition" for d in docs)


@pytest.mark.parametrize("env", ["kind", "eks"])
def test_every_application_that_installs_crds_uses_server_side_apply(env):
    apps = applications(env)
    installing = {
        name for name, docs in budget.render_apps(env) if name in apps and installs_crds(docs)
    }
    # the charts known to bring CRDs must show up (else the render missed them)
    expected = {"argo-rollouts", "kube-prometheus-stack"}
    if env == "eks":
        expected.add("external-secrets")
    assert expected <= installing, sorted(installing)
    missing = sorted(n for n in installing if SSA not in sync_options(apps[n]))
    assert not missing, f"{env}: these Applications install CRDs without {SSA}: {missing}"
