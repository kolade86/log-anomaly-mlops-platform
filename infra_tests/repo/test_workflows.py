"""The GitHub workflows: exactly five, with the triggers they're meant to have; pinned
actions, least privilege, no secrets; AWS only behind environments and a set
AWS_ACCOUNT_ID; the images pipeline's steps, and a tag commit that can't start it again.
Run by the tests workflow (repo job)."""

import re
import sys
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
TF = ROOT / "terraform"
WORKFLOWS = ROOT / ".github/workflows"
ACCOUNT_ID = re.compile(r"(?<![0-9a-f])[0-9]{12}(?![0-9a-f])")  # not inside a digest
ARN_WITH_ACCOUNT = re.compile(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:[0-9]")
LOCAL_ONLY = ("backend.hcl", "terraform.tfvars")  # gitignored: they name the account on purpose
IMAGE_PATHS = [
    "**", "!docs/**", "!deploy/**", "!monitoring/**", "!scripts/**", "!.github/**",
    "!terraform/**", "!infra_tests/**", "scripts/lib/images.sh", "scripts/image_tag.sh",
    "scripts/check_serve_deps.py", ".github/workflows/images.yml",
]  # fmt: skip
# The five workflows and their triggers. Changing one means changing this table.
TRIGGERS = {
    "tests.yml": {
        "push": {"branches-ignore": ["main"]},
        "pull_request": {"branches": ["main"]},
    },
    "terraform-checks.yml": {
        "pull_request": {
            "branches": ["main"],
            "paths": [
                "terraform/**",
                "infra_tests/terraform/**",
                ".github/workflows/terraform-checks.yml",
            ],
        },
    },  # fmt: skip
    "terraform-plan.yml": {
        "pull_request": {
            "branches": ["main"],
            "paths": [
                "terraform/**",
                "scripts/ci/tf_env.sh",
                ".github/workflows/terraform-plan.yml",
            ],
        },
        "workflow_dispatch": None,
    },  # fmt: skip
    "terraform-apply.yml": {"workflow_dispatch": "inputs"},  # manual only (inputs below)
    "images.yml": {
        "pull_request": {"branches": ["main"], "paths": IMAGE_PATHS},
        "push": {"branches": ["main"], "paths": IMAGE_PATHS},
        "workflow_dispatch": None,
    },
}


def load(name: str) -> dict:
    return yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))


def on(wf: dict) -> dict:
    return wf.get("on", wf.get(True))  # YAML 1.1 reads the key `on` as True


def glob_rx(pattern: str) -> re.Pattern:
    """A GitHub path filter as a regular expression (** any path, * within a folder)."""
    rx = re.escape(pattern).replace(r"\*\*", "\0").replace(r"\*", "[^/]*").replace("\0", ".*")
    return re.compile(rx + r"\Z")


def triggers_on(paths: list[str], path: str) -> bool:
    """GitHub's paths filter: the last pattern that matches decides; ! excludes."""
    included = False
    for p in paths:
        if glob_rx(p.lstrip("!")).match(path):
            included = not p.startswith("!")
    return included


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


# --- the five workflows and their triggers ---------------------------------------------


def test_exactly_these_five_workflows():
    files = sorted(p.name for p in WORKFLOWS.iterdir())
    assert files == sorted(TRIGGERS), f"workflows: {files}"


@pytest.mark.parametrize("name", sorted(TRIGGERS))
def test_triggers_are_as_designed(name):
    got = on(load(name))
    want = TRIGGERS[name]
    assert sorted(got) == sorted(want), name
    for event, spec in want.items():
        if spec in (None, "inputs"):
            continue
        assert got[event] == spec, f"{name}: {event}"


def test_terraform_apply_is_manual_with_a_typed_confirmation():
    wf = load("terraform-apply.yml")
    inputs = on(wf)["workflow_dispatch"]["inputs"]
    assert inputs["action"]["options"] == ["apply", "destroy"]
    assert inputs["confirm"]["required"] is True
    confirm, apply = wf["jobs"]["confirm"], wf["jobs"]["apply"]
    check = " ".join(step["run"] for step in confirm["steps"])
    assert confirm["permissions"] == {} and '[ "$CONFIRM" != "$ACTION dev" ]' in check
    assert apply["needs"] == "confirm" and apply["environment"] == "terraform-apply"
    assert "scripts/ci/tf_env.sh" in yaml.safe_dump(apply)  # the inputs of the local apply


# --- rules for every workflow -----------------------------------------------------------


def test_workflows_pin_actions_and_scope_permissions():
    for path in sorted(WORKFLOWS.glob("*.yml")):
        text = path.read_text(encoding="utf-8")
        for ref in re.findall(r"uses:\s*(\S+)", text):
            assert re.search(r"@[0-9a-f]{40}$", ref), f"{path.name}: {ref} not pinned by SHA"
        for image in re.findall(r"_IMAGE:\s*(\S+)", text):
            assert "@sha256:" in image, f"{path.name}: {image} not pinned by digest"
        wf = yaml.safe_load(text)
        assert wf["permissions"] == {}, f"{path.name}: top-level permissions must be empty"
        for name, job in wf["jobs"].items():
            assert "permissions" in job, f"{path.name}: job {name} sets no permissions"
            perms = job["permissions"] or {}
            if perms.get("id-token") == "write":  # AWS through OIDC: only behind an environment
                assert job.get("environment"), f"{path.name}: job {name}"
            writes = {k for k, v in perms.items() if v == "write"} - {"id-token"}
            if (path.name, name) == ("images.yml", "tag-commit"):
                assert writes == {"contents"}, "tag-commit: contents: write, nothing more"
                assert not job.get("environment"), "tag-commit: no AWS"
            else:
                assert not writes, f"{path.name}: job {name} writes {writes}"


def test_no_secrets_in_workflows():
    # AWS through OIDC, account and region from repository variables; GitHub's own
    # token only where it's needed (github.token), never a stored secret
    for path in WORKFLOWS.glob("*.yml"):
        assert not re.search(r"\bsecrets\.\w", path.read_text(encoding="utf-8")), path.name


def test_aws_jobs_skip_without_a_sandbox_and_use_their_own_environment():
    expected = {
        ("terraform-plan.yml", "plan"): ("terraform-plan", "log-anomaly-github-terraform"),
        ("terraform-apply.yml", "apply"): ("terraform-apply", "log-anomaly-github-terraform"),
        ("images.yml", "publish"): ("build", "log-anomaly-github-build"),
    }
    for (file, job_name), (env, role) in expected.items():
        wf = load(file)
        job = wf["jobs"][job_name]
        assert job["environment"] == env, file
        gate = job.get("if") or wf["jobs"][job["needs"]].get("if", "")
        assert "vars.AWS_ACCOUNT_ID != ''" in gate, file
        dumped = yaml.safe_dump(job)
        assert f":role/{role}" in dumped and "vars.AWS_REGION" in dumped, file
    plan = (WORKFLOWS / "terraform-plan.yml").read_text()
    assert "-lock=false" in plan and "terraform apply" not in plan
    oidc = (TF / "modules/github-oidc/main.tf").read_text()
    for env in ("terraform-plan", "terraform-apply", "build"):
        assert f'"{env}"' in oidc, env


def test_nothing_account_specific_in_workflows_and_scripts():
    assert_no_account_ids([*(ROOT / ".github").rglob("*.yml"), *(ROOT / "scripts").rglob("*.sh")])


# --- the images pipeline ---------------------------------------------------------------


def test_the_images_workflow_builds_checks_and_publishes_every_image():
    images = (ROOT / "scripts/lib/images.sh").read_text()
    names = re.findall(r'^\s+"([a-z]+)\|', images, re.M)
    wf = load("images.yml")
    for job in ("build", "publish"):
        built = [i["name"] for i in wf["jobs"][job]["strategy"]["matrix"]["include"]]
        assert sorted(built) == sorted(names), job
    steps = " ".join(s.get("name", "") for s in wf["jobs"]["build"]["steps"])
    for step in ("hadolint", "Build", "Trivy, fail on CRITICAL", "SBOM (Syft, SPDX JSON)",
                 "Upload the SBOM"):  # fmt: skip
        assert step in steps, step
    build = yaml.safe_dump(wf["jobs"]["build"])
    assert "--failure-threshold warning" in build and "spdx-json" in build
    publish = wf["jobs"]["publish"]
    assert "refs/heads/main" in publish["if"] and "pull_request" in publish["if"]
    run = " ".join(s.get("run", "") for s in publish["steps"])
    assert "cosign sign --yes" in run and "--key" not in run  # keyless
    # the full SBOM as an OCI referrer in ECR (ORAS); Rekor gets only a small attestation
    assert "oras attach --artifact-type application/spdx+json" in run
    assert "--distribution-spec v1.1-referrers-api" in run  # never the tag fallback
    assert "cosign attest --yes --type custom --predicate sbom/predicate.json" in run
    assert "--type spdxjson" not in run  # the whole SBOM in Rekor: Airflow's fails


def test_oras_runs_from_its_pinned_image_with_its_own_login():
    wf = load("images.yml")
    assert "@sha256:" in wf["env"]["ORAS_IMAGE"]
    steps = {s.get("name"): s for s in wf["jobs"]["publish"]["steps"]}
    setup = steps["Set up ORAS"]["run"]
    assert '"$ORAS_IMAGE"' in setup and '"$RUNNER_TEMP/oras/auth:/root/.docker"' in setup
    assert "--password-stdin" in setup and "GITHUB_PATH" in setup
    names = list(steps)
    assert names.index("Log in to ECR") < names.index("Set up ORAS")
    assert names.index("Set up ORAS") < names.index("Already in ECR, signed and attested?")
    assert 'rm -rf "$RUNNER_TEMP/oras/auth"' in steps["Log out"]["run"]


def test_signing_is_retried_and_a_rerun_signs_an_image_pushed_unsigned():
    """Stage 9: a Rekor error after the push; the re-run found the tag and skipped."""
    steps = {s.get("name"): s for s in load("images.yml")["jobs"]["publish"]["steps"]}
    present = steps["Already in ECR, signed and attested?"]
    assert "cosign verify " in present["run"]
    assert "cosign verify-attestation --type custom" in present["run"]
    # the referrer the attestation names: attached to this image, holding that SBOM
    assert "oras manifest fetch" in present["run"]
    assert ".subject.digest == $d and .layers[0].digest == $s" in present["run"]
    assert "refs/heads/main" in present["env"]["IDENTITY"]  # only this workflow, on main
    assert steps["Build and push"]["if"] == "steps.present.outputs.present == 'false'"
    sign = steps["Sign (Cosign, keyless) and attach the SBOM"]
    assert sign["if"] == "steps.present.outputs.signed == 'false'"
    assert "steps.present.outputs.digest" in sign["env"]["DIGEST"]  # pushed earlier
    assert "retry cosign sign --yes" in sign["run"]
    assert "retry cosign attest --yes" in sign["run"]
    assert "-ge 3" in sign["run"]  # 3 tries
    names = list(steps)
    assert names.index("Set up Cosign") < names.index("Already in ECR, signed and attested?")


def test_image_sizes_mean_the_same_on_any_docker_image_store():
    (size,) = [s for s in load("images.yml")["jobs"]["build"]["steps"] if s.get("name") == "Size"]
    assert "du" in size["run"] and "-sxb /" in size["run"]  # the filesystem, inside the image
    assert ".Size" not in size["run"]  # the compressed size with the containerd store
    assert "io.containerd.snapshotter" in size["run"]  # which store, printed


def test_the_eks_alert_routes_are_tested_with_amtool():
    (step,) = [s for s in load("tests.yml")["jobs"]["deploy"]["steps"]
               if s.get("name") == "amtool routes test (EKS)"]  # fmt: skip
    run = step["run"]
    assert "--verify.receivers" in run
    assert "route sns,monitor-webhook alertname=FeatureDriftDetected severity=warning" in run
    assert "route monitor-webhook alertname=CPUThrottlingHigh severity=info" in run


def test_the_tag_commit_cannot_start_the_images_workflow_again():
    wf = load("images.yml")
    job = wf["jobs"]["tag-commit"]
    assert job["needs"] == ["tag", "publish"] and "refs/heads/main" in job["if"]
    dumped = yaml.safe_dump(job, width=1000)
    # 1. pushed with GITHUB_TOKEN: GitHub starts no workflow for its pushes
    tokens = re.findall(r"\$\{\{\s*([\w.-]+)\s*\}\}", dumped)
    assert "github.token" in tokens and not any(t.startswith("secrets.") for t in tokens)
    assert "[skip ci]" in dumped and "github-actions[bot]" in dumped
    assert "scripts/set_image_tag.sh" in dumped
    # 2. the files it changes are no image input: not in the paths of `images`, nor in
    #    the inputs the tag is computed from (scripts/lib/images.sh)
    files = re.search(r"FILES=\((.*?)\)", (ROOT / "scripts/set_image_tag.sh").read_text(), re.S)
    files = files.group(1).split()
    assert files, "set_image_tag.sh: no FILES"
    for event in ("push", "pull_request"):
        for f in files:
            assert not triggers_on(on(wf)[event]["paths"], f), f"{f} would start images"
    # INPUTS: the repo (.) minus :(exclude)<folder> pathspecs
    spec = re.search(r"^INPUTS=\((.*?)\)$", (ROOT / "scripts/lib/images.sh").read_text(),
                     re.S | re.M).group(1)  # fmt: skip
    excluded = re.findall(r":\(exclude\)([\w.-]+)", spec)
    assert spec.split()[0] == "." and excluded, "INPUTS changed shape: update this test"
    for f in files:
        assert f.split("/")[0] in excluded, f"{f} is an image input: a commit changes the tag"


def test_the_path_filter_matcher():
    assert triggers_on(IMAGE_PATHS, "src/log_anomaly/api.py")
    assert triggers_on(IMAGE_PATHS, "scripts/image_tag.sh")
    assert not triggers_on(IMAGE_PATHS, "deploy/charts/mlflow/values-eks.yaml")
    assert not triggers_on(IMAGE_PATHS, "docs/runbook-eks.md")


# --- the tests workflow's change groups --------------------------------------------------


def changed(*paths: str) -> dict[str, bool]:
    sys.path.insert(0, str(ROOT / "scripts/ci"))
    import changed as c  # noqa: PLC0415

    return c.groups_for(list(paths))


def test_each_job_runs_only_for_its_own_files():
    none = {"app": False, "deploy": False, "repo": False}
    assert changed("src/log_anomaly/api.py") == {**none, "app": True}
    assert changed("monitoring/prometheus/rules/alerts.yml") == {**none, "deploy": True}
    assert changed("scripts/eks_ports.sh") == {**none, "repo": True}
    assert changed("docs/runbook-eks.md") == none
    assert changed("terraform/modules/iam/main.tf") == none  # terraform-checks' job
    assert changed("docker/airflow/Dockerfile") == {**none, "app": True, "deploy": True}
    assert all(changed(".github/workflows/tests.yml").values())
    assert all(changed("scripts/ci/changed.py").values())


def test_the_jobs_of_the_tests_workflow_use_the_groups():
    wf = load("tests.yml")
    for job in ("app", "deploy", "repo"):
        assert wf["jobs"][job]["if"] == f"needs.changes.outputs.{job} == 'true'", job
    steps = yaml.safe_dump(wf["jobs"], width=1000)
    for check in ("pre-commit run", "pytest -q tests", "check_budget.py --rendered --env kind",
                  "check_budget.py --rendered --env eks", "check rules", "test rules",
                  "check-config", "alertmanager_config.py", "pytest -q infra_tests/deploy",
                  "pytest -q infra_tests/repo", "shellcheck.sh", "actionlint"):  # fmt: skip
        assert check in steps, check
