# Runbook: the platform on EKS (Pluralsight Cloud sandbox)

One sequence brings a **new sandbox account** from nothing to the whole platform: VPC,
EKS, RDS, S3, ECR and Secrets Manager from Terraform, then Argo CD, which installs
everything else from Git, as rehearsed on kind (stage 8). Tear-down removes it all except
the Terraform state bucket. Nothing is restored: a new account starts with an empty
registry ("rebuild, not restore", [design.md](design.md) section 6).

Who does what:
- **You, locally:** only what must exist before GitHub can reach AWS (the state bucket
  and GitHub's OIDC trust), the data upload, the training trigger and promotion.
- **GitHub workflows**, through OIDC (no stored AWS keys): every other change to AWS.
  `terraform-apply` waits for your approval (the `terraform-apply` environment).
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
- **main is current:** the workflows run from main, and Argo CD syncs main.

## Start-up

| # | Step | Who | What happens | Expected time |
|---|---|---|---|---|
| 1 | `scripts/eks_up.sh` | you, locally | Checks the identity and region; counts the account's IAM roles and recommends `app_role_mode`; refuses if the account already has instances (stopped ones count); creates the state bucket (`terraform/bootstrap-backend.sh`); applies `terraform/github-oidc` (GitHub's OIDC provider, `github-terraform`, `github-build`); prints the next steps with your values | 2–3 min |
| 2 | Repository variables and environments | you, on GitHub | Variables: `AWS_ACCOUNT_ID`, `AWS_REGION`, `SANDBOX_ACTIVE=true`, `APP_ROLE_MODE`, `EKS_ADMIN_ARNS` (your role, for kubectl). Environments: `terraform-plan`, `terraform-apply` (required reviewer: you), `build` | ~5 min (the environments only once per repo) |
| 3 | **terraform-apply**, `action=apply`, confirm `apply` | workflow (you approve) | Phase 1: network, EKS with add-ons and 5 nodes (maxPods 30), RDS, S3, ECR, IAM, the Secrets Manager secrets (values generated, never in state). Phase 2 is skipped: the images aren't in ECR yet | 20–25 min (EKS ~10, nodes ~4, RDS in parallel) |
| 4 | **images**, run on main | workflow | Builds the 5 images, runs their checks, scans them with Trivy, pushes them to ECR tagged with `scripts/image_tag.sh` | 15–25 min |
| 5 | **terraform-apply** again | workflow (you approve) | Phase 2: Argo CD and the root Application, with the account's facts. Then waits (up to 30 min, informational) for the Applications | 3–5 min, plus the wait |
| 6 | Sync | Argo CD | In waves: ESO, then platform-base (namespaces, the ClusterSecretStore, the ExternalSecrets, the `db-setup` Job), metrics-server/Argo Rollouts/monitoring, MLflow, then Airflow and our apps | 10–15 min (image pulls from ECR) |
| 6a | Secrets | ESO | Each namespace gets only its keys (table below); `db-setup` creates the `mlflow` and `airflow` databases and users on RDS | ~1 min, inside step 6 |
| 7 | `aws eks update-kubeconfig --name log-anomaly --alias log-anomaly-eks`, then `scripts/eks_ports.sh` | you, locally | kubectl access (your role is a cluster admin through `EKS_ADMIN_ARNS`) and the UIs. Passwords: `scripts/eks_ports.sh --passwords` | ~1 min |
| 8 | `scripts/eks_up.sh data` | you, locally | `dvc push` of `data/raw` only (1.6 GB) to the account's DVC bucket | 3–10 min (upload) |
| 9 | Trigger `log_anomaly_training` with `{"git_ref": "main", "force_all": true}` | you, in Airflow | All four stages run on the training node (`force_all`: nothing is cached in a new account); v1 registered as `challenger` | 20–40 min (an estimate: parsing 11 M lines on a t3.medium) |
| 10 | Promote: `MLFLOW_TRACKING_URI=http://127.0.0.1:5000 python scripts/promote.py --version 1` | you, locally | `champion` → v1 | ~1 min |
| 11 | Pin the version: a PR setting `api.modelVersion: "1"` in `deploy/charts/log-anomaly/values-eks.yaml`; merge it | you, on GitHub | Argo CD starts the API on v1. Until then the API has no pods, and ApiDown fires (expected) | ~5 min |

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
step can be re-run. **Never probe what the sandbox allows** (no `--dry-run`, no "try and
see"): Pluralsight suspends the lab for that.

| Step | Symptom | What to do |
|---|---|---|
| 1 | "the account already has N instances" | A previous session's nodes are still there: run the destroy (below), or check the EC2 console. |
| 1 | `create-bucket` or the github-oidc apply fails | Are you signed in to the sandbox (`aws sts get-caller-identity`), in an allowed region? |
| 1 | "couldn't read api.github.com" | GitHub's API rate limit or no network: wait and re-run. |
| 3, 5 | the job is skipped | `SANDBOX_ACTIVE` isn't `true`. |
| 3, 5 | `Could not assume role with OIDC` | The variables (`AWS_ACCOUNT_ID`, `AWS_REGION`), or the run isn't in the `terraform-apply` environment, or step 1's github-oidc apply didn't finish. |
| 3 | a validation error | A value outside the sandbox's list (instance type, DB class, region, node count, volume size, role count). |
| 3 | `UnsupportedAvailabilityZoneException` | Change the zone IDs (`local.az_ids` in the network module) in a PR. |
| 3 | node group `CREATE_FAILED` | `aws eks describe-nodegroup --cluster-name log-anomaly --nodegroup-name platform` (health issues); often the CNI add-on: `aws eks describe-addon --cluster-name log-anomaly --addon-name vpc-cni`. |
| 3 | an add-on stuck `DEGRADED` | coredns and metrics-server need Ready nodes; re-run the workflow. |
| 3, 5 | AccessDenied, or the lab is suspended | Stop. Don't retry to see what's allowed; compare what was refused with the sandbox's list. |
| 4 | push denied | `vars.AWS_ACCOUNT_ID`/`AWS_REGION`, or the run isn't in the `build` environment, or step 3 hasn't created the repositories yet. A tag already in ECR is skipped (tags are immutable). |
| 4 | Trivy fails (api or monitor) | A fixable CRITICAL: update the base image or the package in a PR. |
| 5 | "images missing in ECR" | Run step 4 first (the tag follows main's image inputs). |
| 5 | Helm timeout installing Argo CD | `kubectl -n argocd get pods`; re-run the workflow. |
| 6 | an app stays Progressing or Degraded | Argo CD UI (`scripts/eks_ports.sh`) or `kubectl -n argocd get applications`, then the app's pods: `ImagePullBackOff` means step 4; Pending pods: `scripts/check_budget.py --live --env eks`. |
| 6a | an ExternalSecret `SecretSyncedError` | `kubectl -n <ns> describe externalsecret <name>`; ESO's logs (`kubectl -n external-secrets logs deploy/external-secrets`). AccessDenied: the ESO role or its Pod Identity association. |
| 6a | `db-setup` Job fails (namespace `external`) | Its logs: RDS unreachable (the security group) or `rds-master` not synced yet (it retries). |
| 8 | S3 AccessDenied | Your local credentials expired: sign in again. |
| 9 | a task fails | Its log in Airflow (stored in the `airflow-logs` bucket); `kubectl -n airflow get pods` while it runs. |

## Tear-down

| # | Step | Who | What happens | Expected time |
|---|---|---|---|---|
| 1 | **terraform-apply**, `action=destroy`, confirm `destroy` | workflow (you approve) | Deletes the root Application and waits until Argo CD has removed its apps; `terraform destroy` (buckets and repositories are emptied: `force_destroy`; secrets deleted without a recovery window); lists what's still tagged and the instances left | 15–25 min |
| 2 | `scripts/eks_down.sh` | you, locally | Refuses unless step 1 left the AWS layer's state empty; destroys `terraform/github-oidc`; lists anything still tagged `project=log-anomaly` (the tag index lags a few minutes) and counts the instances (expect 0) | 1–2 min |
| 3 | `SANDBOX_ACTIVE=false` | you, on GitHub | The AWS jobs skip from now on | — |

If `terraform destroy` fails, run step 1 again: it picks up where it stopped. A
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

| Workflow | Runs on | AWS | Permissions |
|---|---|---|---|
| `unit-tests` | every PR and push to main | none | `contents: read` |
| `terraform-checks` | PRs touching `terraform/` | none (mocked providers) | `contents: read` |
| `deploy-checks` | PRs touching `deploy/`, `monitoring/` | none | `contents: read` |
| `images` | PRs and pushes to main touching an image input; manual | push job only: `github-build`, environment `build` | build: `contents: read`; push: `+ id-token: write` |
| `terraform-plan` | PRs touching `terraform/`; manual | `github-terraform`, environment `terraform-plan` | `contents: read`, `id-token: write` |
| `terraform-apply` | manual only, typed confirmation | `github-terraform`, environment `terraform-apply` | `contents: read`, `id-token: write` |

The AWS jobs skip cleanly while `SANDBOX_ACTIVE` isn't `true`. `AWS_ACCOUNT_ID` and
`AWS_REGION` come from repository variables, set each session, never from Git.

## What runs where

- **Terraform** ([terraform/](../terraform/)): `bootstrap-backend.sh` and the
  `github-oidc` root (you, locally); the `environments/sandbox` root (the workflows), wiring
  the modules `network`, `eks`, `rds`, `storage`, `ecr`, `secrets`, `iam`, `argocd`.
  Validations refuse what the sandbox doesn't allow; `terraform test` checks them offline.
- **Argo CD** syncs [deploy/argocd/apps/](../deploy/argocd/apps/) with `env=eks`: the same
  charts as kind, with `values-eks.yaml` / `eks.yaml` holding the differences, and the
  account's facts (registry, image tag, RDS endpoint and secret, buckets, region) from
  Terraform through the root Application. The served model version is pinned in Git.
- **S3** through EKS Pod Identity (`app_role_mode`: one shared role, or one per app);
  **RDS** at `postgres.external` (an ExternalName), TLS required; **no persistent volumes**;
  Airflow's task logs in the `airflow-logs` bucket.
