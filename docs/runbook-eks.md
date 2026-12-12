# Runbook: the platform on EKS (Pluralsight Cloud sandbox)

One sequence brings a **new sandbox account** from nothing to the whole platform: VPC,
EKS, RDS, S3, ECR and Secrets Manager from Terraform, then Argo CD, which installs
everything else from Git, as rehearsed on kind (stage 8). Tear-down removes it all except
the Terraform state bucket. Nothing is restored: a new account starts with an empty
registry ("rebuild, not restore", [design.md](design.md) section 6).

Who does what:
- **You, locally:** every change to AWS. One Terraform root,
  `terraform/environments/dev`, holds the whole AWS layer, GitHub's OIDC trust
  included; you apply it twice (without Argo CD, then with it). Also the data upload, the
  training trigger and promotion.
- **GitHub workflows**, through OIDC (no stored AWS keys): `images` pushes the images to
  ECR (the `github-build` role, which your first apply creates); `terraform-plan` shows on
  each pull request what your next apply would change. Neither changes the infrastructure.
- **Argo CD:** everything in the cluster, from Git.
- **External Secrets Operator (ESO):** copies the secrets from Secrets Manager into the
  namespaces that need them.

Where the sandbox forces a departure from production practice, it is written down in
[sandbox-tradeoffs.md](sandbox-tradeoffs.md).

## Before you start

- **Tools:** `aws` (v2), `terraform` 1.16, `python` 3.12 with this repo's dev environment
  (`dvc`, `mlflow`), `curl`, and a `kubectl` within one minor version of the cluster
  (1.36 to 1.38 for EKS 1.37). The scripts look for one and say which they use; an old
  kubectl first on `PATH` is skipped. `KUBECTL=<path>` overrides.
- **Sign in** to the sandbox account (the lab's keys with `aws configure`, or
  `aws sso login`). Region **us-east-1** (default) or **us-west-2**: `AWS_REGION=us-west-2`.
- **main is current:** the images workflow runs from main, and Argo CD syncs main.

## Start-up

| # | Step | Who | What happens | Expected time |
|---|---|---|---|---|
| 1 | `scripts/eks_up.sh` | you, locally | Checks the identity and region; creates the state bucket `log-anomaly-<account-id>-tfstate` and runs `terraform init` (`terraform/bootstrap-backend.sh`); prints the next steps (no account ID or ARN on screen) | ~1 min |
| 2 | `terraform.tfvars` | you, locally | Copy `terraform/environments/dev/terraform.tfvars.example` and fill it in: `region`, `app_role_mode = "shared"`, `github` (owner, repo and their numeric IDs from `https://api.github.com/repos/<owner>/<repo>`), `install_argocd = false`. **No account ID anywhere:** the account comes from your credentials at apply time, and whoever runs the apply becomes the cluster admin (an assumed-role session counts as its role). `eks_admin_principal_arns` only to name other admins (yourself included) | ~5 min |
| 3 | **First apply:** `terraform -chdir=terraform/environments/dev apply` | you, locally | The whole AWS layer: network, EKS with add-ons and 5 nodes (maxPods 30), RDS, S3, ECR, IAM, the Secrets Manager secrets (values generated, never in state), and GitHub's OIDC provider with `github-terraform` and `github-build`. No Argo CD yet | 20–25 min (EKS ~10, nodes ~4, RDS in parallel) |
| 4 | GitHub variables and the `build` environment | you, on GitHub | Repository variables (Settings > Secrets and variables > Actions > Variables): `AWS_ACCOUNT_ID` (`aws sts get-caller-identity --query Account --output text`: the only place the account ID is written down), `AWS_REGION`. A set `AWS_ACCOUNT_ID` is what turns the workflows' AWS jobs on. An environment named `build` (Settings > Environments; once per repo). Optional: an environment named `terraform-plan`, for the plan on pull requests | ~5 min |
| 5 | **images**, Run workflow on main | workflow | Builds the 5 images, runs their checks, scans them with Trivy, pushes them to ECR as `github-build`. Its summary shows the **image tag** | 15–25 min |
| 6 | **Second apply:** in `terraform.tfvars` set `install_argocd = true`, `repo_url` and `image_tag` (from step 5); then `terraform -chdir=terraform/environments/dev apply` | you, locally | Argo CD and the root Application, with the account's facts | 3–5 min |
| 7 | Sync | Argo CD | In waves: ESO, then platform-base (namespaces, the ClusterSecretStore, the ExternalSecrets, the `db-setup` Job), metrics-server/Argo Rollouts/monitoring, MLflow, then Airflow and our apps | 10–15 min (image pulls from ECR) |
| 7a | Secrets | ESO | Each namespace gets only its keys (table below); `db-setup` creates the `mlflow` and `airflow` databases and users on RDS | ~1 min, inside step 7 |
| 8 | `scripts/eks_ports.sh` | you, locally | Adds the kubeconfig context `log-anomaly-eks` if it's missing, then port-forwards Argo CD (8081), MLflow (5000), Airflow (8080), Grafana (3000), Prometheus (9090), the API (8000) and the monitor (8090) to 127.0.0.1. Passwords: `scripts/eks_ports.sh --passwords` | ~1 min |
| 9 | `scripts/eks_up.sh data` | you, locally | `dvc push` of `data/raw` only (1.6 GB) to the account's DVC bucket | 3–10 min (upload) |
| 10 | Trigger `log_anomaly_training` with `{"git_ref": "main", "force_all": true}` | you, in Airflow | All four stages run on the training node (`force_all`: nothing is cached in a new account); v1 registered as `challenger` | 20–40 min (an estimate: parsing 11 M lines on a t3.medium) |
| 11 | Promote: `MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/promote.py --version 1` | you, locally | `champion` → v1 | ~1 min |
| 12 | Pin the version: a PR setting `api.modelVersion: "1"` in `deploy/charts/log-anomaly/values-eks.yaml`; merge it | you, on GitHub | Argo CD starts the API on v1. Until then the API has no pods, and ApiDown fires (expected) | ~5 min |

Total to a serving API: about **1.5–2 hours**, most of it EKS creation, image builds and
the first training run.

### Which namespace sees which secret

Secrets Manager holds one secret per value, under the prefix `log-anomaly/`; RDS manages
the master user's own secret. ESO reads them through EKS Pod Identity (a role that may read
only `log-anomaly/*` and the RDS master secret), and its ClusterSecretStore serves only the
namespaces below.

| Namespace | Kubernetes Secret | Keys | From (Secrets Manager) |
|---|---|---|---|
| `external` | `rds-master` | username, password | the RDS-managed master secret |
| `external` | `db-app-passwords` | mlflow, airflow | `mlflow-db-password`, `airflow-db-password` |
| `mlflow` | `mlflow` | `MLFLOW_BACKEND_STORE_URI` (TLS required) | `mlflow-db-password` |
| `airflow` | `airflow-metadata` | connection, async-connection (TLS required) | `airflow-db-password` |
| `airflow` | `airflow-fernet-key` | fernet-key | `airflow-fernet-key` |
| `airflow` | `airflow-jwt-secret` | jwt-secret | `airflow-jwt-secret` |
| `airflow` | `airflow-api-secret-key` | api-secret-key | `airflow-api-secret-key` |
| `airflow` | `airflow-admin` | password | `airflow-admin-password` |
| `monitoring` | `grafana-admin` | admin-user, admin-password | `grafana-admin-password` |
| `log-anomaly`, `argocd` | none | | |

Airflow's **task pods get no secret at all**: their pod template carries no database
credentials (they talk to the API server only), and they reach S3 through Pod Identity.

## When a step fails

Fix the cause (a small PR to main if it's in the repo), then re-run the same step: every
step can be re-run, and `terraform apply` picks up where it stopped. **Never probe what
the sandbox allows** (no `--dry-run`, no "try and see"): Pluralsight suspends the lab for
that.

| Step | Symptom | What to do |
|---|---|---|
| 1 | `create-bucket` fails | Are you signed in to the sandbox (`aws sts get-caller-identity`), in an allowed region? |
| 3, 6 | a validation error | A value outside the sandbox's list (instance type, DB class, region, node count, volume size, role count), a missing input (`github`; `repo_url` and `image_tag` for the second apply), or an `sts` session ARN in `eks_admin_principal_arns` (remove the line: the default is you). |
| 3, 6 | the warning "isn't in eks_admin_principal_arns" | You listed admins without yourself: add your role or user ARN, or remove `eks_admin_principal_arns` (the default makes whoever applies the admin), then apply again; otherwise the second apply can't install Argo CD. |
| 3 | `EntityAlreadyExists` for the OIDC provider or a `log-anomaly-github-*` role | Left over from the old `terraform/github-oidc` root: destroy it there first (from a checkout that still has it), then apply. |
| 3 | `UnsupportedAvailabilityZoneException` | Change the zone IDs (`local.az_ids` in `main.tf`) in a PR. |
| 3 | node group `CREATE_FAILED` | `aws eks describe-nodegroup --cluster-name log-anomaly --nodegroup-name platform` (health issues); often the CNI add-on: `aws eks describe-addon --cluster-name log-anomaly --addon-name vpc-cni`. |
| 3 | an add-on stuck `DEGRADED` | coredns and metrics-server need Ready nodes; apply again. |
| 3, 6 | AccessDenied, or the lab is suspended | Stop. Don't retry to see what's allowed; compare what was refused with the sandbox's list. |
| 5 | the jobs are skipped | The repository variable `AWS_ACCOUNT_ID` isn't set. |
| 5 | `Could not assume role with OIDC` | The variables (`AWS_ACCOUNT_ID`, `AWS_REGION`), the run isn't in the `build` environment, or `github` in `terraform.tfvars` names another repository. |
| 5 | Trivy fails (api or monitor) | A fixable CRITICAL: update the base image or the package in a PR. A tag already in ECR is skipped (tags are immutable). |
| 6 | Helm timeout installing Argo CD | `kubectl -n argocd get pods`; apply again. |
| 7 | an app stays Progressing or Degraded | Argo CD UI (`scripts/eks_ports.sh`) or `kubectl -n argocd get applications`, then the app's pods: `ImagePullBackOff` means a wrong `image_tag` or step 5 didn't push; Pending pods: `scripts/check_budget.py --live --env eks`. |
| 7a | an ExternalSecret `SecretSyncedError` | `kubectl -n <ns> describe externalsecret <name>`; ESO's logs (`kubectl -n external-secrets logs deploy/external-secrets`). AccessDenied: the ESO role or its Pod Identity association. |
| 7a | `db-setup` Job fails (namespace `external`) | Its logs: RDS unreachable (the security group) or `rds-master` not synced yet (it retries). |
| 9 | S3 AccessDenied | Your local credentials expired: sign in again. |
| 10 | a task fails | Its log in Airflow (stored in the `airflow-logs` bucket); `kubectl -n airflow get pods` while it runs. |

## Tear-down

| # | Step | Who | What happens | Expected time |
|---|---|---|---|---|
| 1 | `scripts/eks_down.sh` | you, locally | Deletes the root Application and waits until Argo CD has removed its apps; `terraform destroy` of the whole root (buckets and repositories are emptied: `force_destroy`; secrets deleted without a recovery window; GitHub's OIDC trust included); lists anything still tagged `project=log-anomaly` (the tag index lags a few minutes) and counts the instances (expect 0) | 15–25 min |
| 2 | Delete the `AWS_ACCOUNT_ID` repository variable | you, on GitHub | The AWS jobs skip from now on | — |

If `terraform destroy` fails, run `scripts/eks_down.sh` again: it picks up where it stopped. A
`DependencyViolation` on the VPC or a subnet usually means a leftover network interface:
wait a few minutes (the CNI releases them) and re-run.

### Delete the state bucket

The state bucket stays, so a later `terraform` can still read what it made. The sandbox
deletes it with the account. To delete it yourself, empty it first, versions included:

```bash
B=log-anomaly-$(aws sts get-caller-identity --query Account --output text)-tfstate
aws s3api list-object-versions --bucket "$B" --output json \
  --query '{Objects: [Versions, DeleteMarkers][][].{Key: Key, VersionId: VersionId}}' > versions.json
aws s3api delete-objects --bucket "$B" --delete file://versions.json && rm versions.json
aws s3api delete-bucket --bucket "$B"
```

## The workflows

None of them changes the infrastructure: you apply it locally. Each runs only when its
own files change, and only its own tests: the application's tests are in `tests/`, the
infrastructure's in `infra_tests/<workflow's area>/`.

| Workflow | Triggers | What it runs | AWS |
|---|---|---|---|
| `unit-tests` | pull requests changing `src/`, `tests/`, `dags/`, `docker/`, `scripts/*.py`, `pyproject.toml`, `requirements*.txt`, `params.yaml`, `dvc.yaml`, `dvc.lock`, `.pre-commit-config.yaml` or the workflow | pre-commit (every file), `pytest tests` | none |
| `terraform-checks` | pull requests changing `terraform/`, `infra_tests/terraform/` or the workflow | `terraform fmt`, `validate`, `terraform test` (mocked providers), tflint, `pytest infra_tests/terraform` | none |
| `terraform-plan` | pull requests changing `terraform/`, `scripts/ci/tf_env.sh` or the workflow; manual | `terraform plan` with the inputs of your last apply (read from the state), never an apply, no state lock; skipped while `AWS_ACCOUNT_ID` is empty, or before the first apply | `github-terraform`, environment `terraform-plan` |
| `deploy-checks` | pull requests changing `deploy/`, `monitoring/`, `infra_tests/deploy/`, `compose.yaml`, `docker/airflow/Dockerfile`, `scripts/check_budget.py`, `terraform/environments/dev/variables.tf` or the workflow | helm lint (kind and eks), the resource budget (kind and eks), promtool, amtool, `pytest infra_tests/deploy` | none |
| `repo-checks` | pull requests changing `scripts/`, `terraform/*.sh`, `docker/**/*.sh`, `.github/workflows/` or `infra_tests/repo/` | `pytest infra_tests/repo` (script modes and shebangs, pinned actions, permissions), shellcheck on every tracked `*.sh` (`scripts/ci/shellcheck.sh`, the same run locally), actionlint | none |
| `images` | pull requests changing an image input; pushes to main changing one; manual | pull request: build the 5 images, their checks, Trivy, the slim serving install; nothing pushed. Push to main or manual: **only while `AWS_ACCOUNT_ID` is set** (otherwise every job is skipped): the same, then push to ECR | push job only: `github-build`, environment `build` |

An image input is any file outside `docs/`, `deploy/`, `monitoring/`, `scripts/`,
`.github/`, `terraform/` and `infra_tests/` (plus the image scripts and the workflow
itself): the same rule as the image tag (`scripts/image_tag.sh`).

Every action is pinned by commit SHA, top-level permissions are empty, and each job asks
only for what it uses (`contents: read`; `id-token: write` only for the AWS jobs, behind
their environments). `AWS_ACCOUNT_ID` and `AWS_REGION` come from repository variables,
set each session and never from Git. `AWS_ACCOUNT_ID` is also the on/off switch: while
it's empty, every AWS job is skipped; delete it at tear-down.

To run every test locally: `pytest tests infra_tests`.

## What runs where

- **Terraform** ([terraform/](../terraform/)): `bootstrap-backend.sh` and one root,
  `environments/dev`, both applied by you, wiring the modules `github-oidc`,
  `network`, `eks`, `rds`, `storage`, `ecr`, `secrets`, `iam`, `argocd`.
  Validations refuse what the sandbox doesn't allow; `terraform test` checks them offline.
- **Argo CD** syncs [deploy/argocd/apps/](../deploy/argocd/apps/) with `env=eks`: the same
  charts as kind, with `values-eks.yaml` / `eks.yaml` holding the differences, and the
  account's facts (registry, image tag, RDS endpoint and secret, buckets, region) from
  Terraform through the root Application. The served model version is pinned in Git.
- **S3** through EKS Pod Identity (`app_role_mode`: one shared role, or one per app);
  **RDS** at `postgres.external` (an ExternalName), TLS required; **no persistent volumes**;
  Airflow's task logs in the `airflow-logs` bucket.
