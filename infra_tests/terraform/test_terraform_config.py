"""The Terraform root (terraform/environments/dev) and its modules: the sandbox's limits,
the IAM roles, no account ID, and agreement with the charts and images they serve.
Run by the terraform-checks workflow (no AWS, no Terraform needed)."""

import re
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]
TF = ROOT / "terraform"
DEV = TF / "environments/dev"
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


def tf_text() -> str:
    return "\n".join(p.read_text() for p in TF.rglob("*.tf") if ".terraform" not in p.parts)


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


def test_ecr_repositories_are_our_images():
    images = (ROOT / "scripts/lib/images.sh").read_text()
    names = re.findall(r'^\s+"([a-z]+)\|', images, re.M)
    main = (DEV / "main.tf").read_text()
    repos = re.search(r'for i in \[([^\]]+)\] : "\$\{local.name\}/\$\{i\}"', main).group(1)
    assert sorted(re.findall(r'"([a-z]+)"', repos)) == sorted(names)


def test_ecr_lifecycle_counts_only_tagged_images():
    """The SBOM referrers are untagged: ECR expires them with their image; a count over
    "any" would let them take places among the 10 and expire an SBOM before its image."""
    ecr = (TF / "modules/ecr/main.tf").read_text()
    assert 'tagStatus      = "tagged"' in ecr and 'tagPatternList = ["*"]' in ecr
    assert '"any"' not in ecr


def test_terraform_and_kind_install_the_same_addons_from_one_pin_list():
    # deploy/addons.yaml pins every add-on once; Terraform (EKS) and kind_up.sh (kind) read it
    addons = yaml.safe_load((ROOT / "deploy/addons.yaml").read_text())
    assert set(addons) == {"argocd", "external-secrets", "kube-prometheus-stack",
                           "argo-rollouts", "metrics-server",
                           "aws-load-balancer-controller"}  # fmt: skip
    assert addons["metrics-server"]["envs"] == ["kind"]  # EKS: the managed add-on
    assert addons["external-secrets"]["envs"] == ["eks"]
    assert addons["aws-load-balancer-controller"]["envs"] == ["eks"]  # kind: replica weights
    cluster = (TF / "modules/cluster/main.tf").read_text()
    assert 'file("${var.deploy_dir}/addons.yaml")' in cluster
    for name in ("argocd", "external-secrets", "kube-prometheus-stack", "argo-rollouts",
                 "aws-load-balancer-controller"):  # fmt: skip
        assert f'local.addons["{name}"].version' in cluster, name
    kind_up = (ROOT / "scripts/kind_up.sh").read_text()
    assert "deploy/addons.yaml" in kind_up
    assert "deploy/argocd/applications" in kind_up
    assert '"${var.deploy_dir}/argocd/applications"' in cluster
    for name in ("argocd", "metrics-server", "kube-prometheus-stack", "argo-rollouts"):
        assert name in kind_up, name
    # no version pinned anywhere else
    assert not re.search(r"version\s*=\s*\"\d", cluster)
    assert "ARGOCD_CHART_VERSION" not in kind_up


def test_terraform_never_passes_an_image_tag():
    variables = (DEV / "variables.tf").read_text()
    assert 'variable "image_tag"' not in variables
    main = (DEV / "main.tf").read_text()
    facts = main[main.index("  facts = ") : main.index("depends_on", main.index("  facts = "))]
    assert "tag" not in facts.lower()


def test_terraform_avoids_what_the_sandbox_forbids():
    text = tf_text()
    for forbidden in ("aws_nat_gateway", "aws_eip", "aws_iam_user", "aws_iam_access_key",
                      'vpc_endpoint_type = "Interface"', "SPOT"):  # fmt: skip
        assert forbidden not in text, forbidden
    assert 'capacity_type   = "ON_DEMAND"' in text
    assert "manage_master_user_password = true" in text
    # no persistent volumes on EKS (the EBS CSI driver isn't on the sandbox's list)
    assert "PersistentVolumeClaim" not in text
    assert "aws-ebs-csi-driver" not in text


def test_iam_roles_fit_the_sandbox_limit():
    # cluster, node, eso, lb_controller plus app (for_each: platform, or 4 per_app
    # roles), and the github-oidc module's github-terraform and github-build: 7 (shared)
    # or 10 (per_app, the whole limit)
    iam = (TF / "modules/iam/main.tf").read_text()
    assert re.findall(r'^resource "aws_iam_role" "(\w+)"', iam, re.M) == [
        "cluster", "node", "eso", "lb_controller", "app"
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
    # applied locally: the terraform-apply workflow only runs by hand, with the same inputs
    apply = yaml.safe_load((ROOT / ".github/workflows/terraform-apply.yml").read_text())
    assert list(apply.get("on", apply.get(True))) == ["workflow_dispatch"]
    variables = (DEV / "variables.tf").read_text()
    default = re.search(r'variable "install_argocd" \{.*?default\s*=\s*(\w+)', variables, re.S)
    assert default.group(1) == "false"  # the first apply leaves Argo CD out
    example = (DEV / "terraform.tfvars.example").read_text()
    for name in ("app_role_mode", "github", "install_argocd", "repo_url"):
        assert re.search(rf"^{name}\s*=", example, re.M), name
    assert not re.search(r"^image_tag\s*=", example, re.M)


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


def test_nothing_account_specific_in_terraform():
    assert_no_account_ids([*TF.rglob("*.tf"), *TF.rglob("*.example"), *TF.rglob("*.hcl"),
                           *TF.rglob("*.sh")])  # fmt: skip


def test_alerts_go_to_sns_with_no_new_role_and_no_address_in_git():
    main = (DEV / "main.tf").read_text()
    # the topic, and Alertmanager's service account on the app role (Pod Identity)
    assert 'source = "../../modules/alerts"' in main and 'name   = "${local.name}-alerts"' in main
    alertmanager = "monitoring/kube-prometheus-stack-alertmanager"
    assert f'"{alertmanager}" = module.iam.app_role_arns[local.alerts_role]' in main
    assert 'alerts_role = var.app_role_mode == "shared" ? "platform" : "monitor"' in main
    # that role may publish to that topic, and only that
    policy = main[main.index('resource "aws_iam_role_policy" "alerts_publish"') :]
    policy = policy[: policy.index("\n}\n")]
    assert re.findall(r'Action\s*=\s*"([^"]+)"', policy) == ["sns:Publish"]
    assert "Resource = module.alerts.topic_arn" in policy
    # no subscription without an address; the address is sensitive and never in Git
    alerts = (TF / "modules/alerts/main.tf").read_text()
    assert 'protocol  = "email"' in alerts and 'nonsensitive(var.email != "") ? 1 : 0' in alerts
    variables = (DEV / "variables.tf").read_text()
    email = re.search(r'variable "alert_email" \{.*?\n\}', variables, re.S).group(0)
    assert 'default     = ""' in email and "sensitive   = true" in email
    example = (DEV / "terraform.tfvars.example").read_text()
    assert re.findall(r"^alert_email\s*=.*$", example, re.M) == ['alert_email = ""']
    for path in [*TF.rglob("*.tf"), *TF.rglob("*.example"), *(ROOT / "deploy").rglob("*.yaml")]:
        if ".terraform" in path.parts:
            continue
        found = re.findall(r"[\w.+-]+@[\w-]+\.[\w.]+", path.read_text())
        assert all(f.endswith(("example.invalid", "users.noreply.github.com")) for f in found), path
    # the topic and region reach kube-prometheus-stack's values; no new IAM role anywhere
    cluster = (TF / "modules/cluster/main.tf").read_text()
    assert "yamlencode({ alerting = var.alerting })" in cluster
    assert "aws_iam_role" not in alerts and 'aws_iam_role"' not in cluster
