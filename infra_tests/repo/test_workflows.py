"""The GitHub workflows: pinned actions, least privilege, AWS only behind environments and
a set AWS_ACCOUNT_ID, and the images they build. Run by the repo-checks workflow."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TF = ROOT / "terraform"
WORKFLOWS = ROOT / ".github/workflows"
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


def on(wf: dict) -> dict:
    return wf.get("on", wf.get(True))  # YAML 1.1 reads the key `on` as True


def test_workflows_pin_actions_and_scope_permissions():
    for path in sorted((ROOT / ".github/workflows").glob("*.yml")):
        text = path.read_text()
        for ref in re.findall(r"uses:\s*(\S+)", text):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{path.name}: {ref} not pinned by SHA"
        wf = yaml.safe_load(text)
        assert wf["permissions"] == {}, f"{path.name}: top-level permissions must be empty"
        for name, job in wf["jobs"].items():
            assert "permissions" in job, f"{path.name}: job {name} sets no permissions"
            perms = job["permissions"] or {}
            if perms.get("id-token") == "write":  # AWS through OIDC: only behind an environment
                assert job.get("environment"), f"{path.name}: job {name}"
            assert perms.get("contents", "read") == "read", f"{path.name}: job {name}"


def test_aws_jobs_skip_without_a_sandbox_and_use_their_own_environment():
    expected = {
        "terraform-plan.yml": ("plan", "terraform-plan", "log-anomaly-github-terraform"),
        "images.yml": ("push", "build", "log-anomaly-github-build"),
    }
    for file, (job_name, env, role) in expected.items():
        wf = yaml.safe_load((ROOT / ".github/workflows" / file).read_text())
        job = wf["jobs"][job_name]
        assert job["environment"] == env, file
        assert "vars.AWS_ACCOUNT_ID != ''" in job["if"], file
        assert f":role/{role}" in yaml.safe_dump(job), file
    plan = (ROOT / ".github/workflows/terraform-plan.yml").read_text()
    assert "-lock=false" in plan and "terraform apply" not in plan
    oidc = (TF / "modules/github-oidc/main.tf").read_text()
    for env in ("terraform-plan", "build"):
        assert f'"{env}"' in oidc, env


def test_the_images_workflow_builds_and_pushes_every_image():
    images = (ROOT / "scripts/lib/images.sh").read_text()
    names = re.findall(r'^\s+"([a-z]+)\|', images, re.M)
    wf = yaml.safe_load((WORKFLOWS / "images.yml").read_text())
    for job in ("build", "push"):
        built = [i["name"] for i in wf["jobs"][job]["strategy"]["matrix"]["include"]]
        assert sorted(built) == sorted(names), job


def test_nothing_account_specific_in_workflows_and_scripts():
    assert_no_account_ids([*(ROOT / ".github").rglob("*.yml"), *(ROOT / "scripts").rglob("*.sh")])


def test_no_workflow_uses_a_separate_on_off_variable():
    # whether a sandbox is up is AWS_ACCOUNT_ID being set, nothing else
    for path in WORKFLOWS.glob("*.yml"):
        assert "SANDBOX_ACTIVE" not in path.read_text(), path.name
