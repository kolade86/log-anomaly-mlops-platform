"""The EKS deployment agrees with itself and with kind (no cluster, no AWS, no helm)."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[1]
TF = ROOT / "terraform"
DEV = TF / "environments/dev"
ACCOUNT_ID = re.compile(r"(?<![0-9a-f])[0-9]{12}(?![0-9a-f])")  # not inside a digest


def tf_text() -> str:
    return "\n".join(p.read_text() for p in TF.rglob("*.tf"))


def test_pod_identities_name_the_service_accounts_the_charts_use():
    main = (DEV / "main.tf").read_text()
    block = main[main.index("app_of = {") : main.index("}", main.index("app_of = {"))]
    app_of = dict(re.findall(r'"([a-z-]+/[a-z-]+)"\s*=\s*"([a-z]+)"', block))
    assert app_of == {
        "mlflow/mlflow": "mlflow",
        "airflow/airflow-worker": "pipeline",
        "airflow/airflow-api-server": "pipeline",
        "log-anomaly/api": "api",
        "log-anomaly/monitor": "monitor",
    }
    assert '"external-secrets/external-secrets" = module.iam.eso_role_arn' in main
    # every app named here has a per_app role in the iam module
    iam = (TF / "modules/iam/main.tf").read_text()
    access = iam[iam.index("app_access = {") : iam.index("shared_access")]
    assert set(re.findall(r"^\s+([a-z]+)\s+= \{", access, re.M)) == set(app_of.values())
    # and the charts use those service accounts
    mlflow = (ROOT / "deploy/charts/mlflow/templates/deployment.yaml").read_text()
    assert "serviceAccountName: mlflow" in mlflow
    for name in ("api", "monitor"):
        chart = (ROOT / f"deploy/charts/log-anomaly/templates/{name}.yaml").read_text()
        assert f"serviceAccountName: {name}" in chart
        assert f'"log-anomaly.serviceAccount" (dict "name" "{name}")' in chart
    eso = yaml.safe_load((ROOT / "deploy/values/external-secrets/values.yaml").read_text())
    assert eso["serviceAccount"]["name"] == "external-secrets"


def test_ecr_repositories_are_our_images_and_the_workflow_builds_them_all():
    images = (ROOT / "scripts/lib/images.sh").read_text()
    names = re.findall(r'^\s+"([a-z]+)\|', images, re.M)
    main = (DEV / "main.tf").read_text()
    repos = re.search(r'for i in \[([^\]]+)\] : "\$\{local.name\}/\$\{i\}"', main).group(1)
    assert sorted(re.findall(r'"([a-z]+)"', repos)) == sorted(names)
    wf = yaml.safe_load((ROOT / ".github/workflows/images.yml").read_text())
    for job in ("build", "push"):
        built = [i["name"] for i in wf["jobs"][job]["strategy"]["matrix"]["include"]]
        assert sorted(built) == sorted(names), job


def test_argocd_is_the_same_chart_and_values_on_kind_and_eks():
    kind_up = (ROOT / "scripts/kind_up.sh").read_text()
    kind_version = re.search(r"^ARGOCD_CHART_VERSION=(\S+)", kind_up, re.M).group(1)
    variables = (DEV / "variables.tf").read_text()
    eks_version = re.search(
        r'variable "argocd_chart_version" \{.*?default\s*=\s*"([^"]+)"', variables, re.S
    ).group(1)
    assert kind_version == eks_version
    assert "-f deploy/argocd/values.yaml" in kind_up
    assert "deploy/argocd/values.yaml" in (DEV / "main.tf").read_text()
    assert "deploy/argocd/root" in kind_up


def test_every_chart_has_eks_values():
    for chart in ("platform-base", "mlflow", "log-anomaly"):
        assert (ROOT / f"deploy/charts/{chart}/values-eks.yaml").is_file(), chart
    for app in ("airflow", "argo-rollouts", "kube-prometheus-stack", "metrics-server"):
        for f in ("values.yaml", "kind.yaml", "eks.yaml"):
            assert (ROOT / f"deploy/values/{app}/{f}").is_file(), f"{app}/{f}"
    for f in ("values.yaml", "eks.yaml"):  # ESO: EKS only (kind has no Secrets Manager)
        assert (ROOT / f"deploy/values/external-secrets/{f}").is_file(), f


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
    assert "PersistentVolumeClaim" not in tf_text()
    assert "aws-ebs-csi-driver" not in tf_text()


def test_terraform_avoids_what_the_sandbox_forbids():
    text = tf_text()
    for forbidden in ("aws_nat_gateway", "aws_eip", "aws_iam_user", "aws_iam_access_key",
                      'vpc_endpoint_type = "Interface"', "SPOT"):  # fmt: skip
        assert forbidden not in text, forbidden
    assert 'capacity_type   = "ON_DEMAND"' in text
    assert "manage_master_user_password = true" in text


def test_iam_roles_fit_the_sandbox_limit():
    # cluster, node, eso plus app (for_each: platform, or 4 per_app roles), and the
    # github-oidc module's github-terraform and github-build: 6 (shared) or 9 (per_app)
    iam = (TF / "modules/iam/main.tf").read_text()
    assert re.findall(r'^resource "aws_iam_role" "(\w+)"', iam, re.M) == [
        "cluster", "node", "eso", "app"
    ]  # fmt: skip
    oidc = (TF / "modules/github-oidc/main.tf").read_text()
    assert len(re.findall(r'^resource "aws_iam_role" ', oidc, re.M)) == 2
    assert "aws_iam_access_key" not in oidc and "aws_iam_user" not in oidc


def test_one_terraform_root_applied_locally():
    roots = sorted(p.parent.relative_to(TF).as_posix() for p in TF.rglob("versions.tf")
                   if "backend" in p.read_text())  # fmt: skip
    assert roots == ["environments/dev"]
    assert not (TF / "github-oidc").joinpath("main.tf").exists()
    main = (DEV / "main.tf").read_text()
    assert 'source = "../../modules/github-oidc"' in main
    assert not (ROOT / ".github/workflows/terraform-apply.yml").exists()
    variables = (DEV / "variables.tf").read_text()
    default = re.search(r'variable "install_argocd" \{.*?default\s*=\s*(\w+)', variables, re.S)
    assert default.group(1) == "false"  # the first apply leaves Argo CD out
    example = (DEV / "terraform.tfvars.example").read_text()
    for name in ("app_role_mode", "github", "install_argocd", "repo_url", "image_tag"):
        assert re.search(rf"^{name}\s*=", example, re.M), name


def test_no_terraform_input_names_the_account():
    # the account comes from the credentials at apply time (data sources), never an input
    example = (DEV / "terraform.tfvars.example").read_text()
    settings = [line for line in example.splitlines() if line and not line.startswith("#")]
    assert not [line for line in settings if "account" in line or "arn:" in line], settings
    variables = (DEV / "variables.tf").read_text()
    assert not re.search(r'variable "[a-z_]*account[a-z_]*"', variables)
    admins = re.search(r'variable "eks_admin_principal_arns" \{.*?\n\}', variables, re.S).group(0)
    assert "default     = []" in admins  # optional: the applier by default
    main = (DEV / "main.tf").read_text()
    assert "data.aws_iam_session_context.current.issuer_arn" in main
    for module in TF.glob("modules/*/variables.tf"):
        assert not re.search(r'variable "[a-z_]*account[a-z_]*"', module.read_text()), module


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
        assert "vars.SANDBOX_ACTIVE == 'true'" in job["if"], file
        assert f":role/{role}" in yaml.safe_dump(job), file
    plan = (ROOT / ".github/workflows/terraform-plan.yml").read_text()
    assert "-lock=false" in plan and "terraform apply" not in plan
    oidc = (TF / "modules/github-oidc/main.tf").read_text()
    for env in ("terraform-plan", "build"):
        assert f'"{env}"' in oidc, env


def test_nothing_account_specific_is_tracked():
    for path in [*TF.rglob("*.tf"), *TF.rglob("*.example"), *TF.rglob("*.hcl"),
                 *(ROOT / "deploy").rglob("*.yaml"), *(ROOT / ".github").rglob("*.yml"),
                 *(ROOT / "scripts").rglob("*.sh")]:  # fmt: skip
        if ".terraform" in path.parts or path.name == ".terraform.lock.hcl":
            continue
        if path.name in ("backend.hcl", "terraform.tfvars") or path.suffix == ".tfvars":
            continue  # gitignored, local: they name the account on purpose
        text = path.read_text()
        if path.name.endswith(".tftest.hcl"):
            continue  # mocked IDs (123456789012), on purpose
        assert not ACCOUNT_ID.search(text), path
        assert not re.search(r"arn:aws:[a-z0-9-]+:[a-z0-9-]*:[0-9]", text), path
