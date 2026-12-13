# Sandbox trade-offs

The platform targets production practice. It runs in a Pluralsight Cloud sandbox, which
limits what may be created (the published list, read 12 Dec 2026: EC2 t2/t3/t3a/t4g micro
to medium and m4/m5 medium/large, at most 9 instances; RDS t3/t4g micro to medium, at most
50 GB; EKS standard support only; at most 10 IAM roles; us-east-1 and us-west-2; no
PrivateLink; NAT gateways, Elastic IPs and EBS not on the list), and an account lasts one
session. Every place where that forces a departure is listed here: what we do, why, and
what production would do. Terraform's `validation` blocks enforce the limits, and
`terraform test` checks them offline.

## Network

| Topic | What we do | Why | Production |
|---|---|---|---|
| Node subnets | Nodes in **public subnets** with public IPv4 addresses, behind security groups; only RDS is in private subnets (no internet route) | No NAT gateway (not on the list), and nodes must reach ECR, EKS and S3 | Nodes in private subnets, egress through NAT gateways (one per AZ) or an egress firewall |
| AWS endpoints | One **S3 gateway endpoint** (free); ECR, STS, Secrets Manager and EKS reached over the internet | No PrivateLink, so no interface endpoints | Interface endpoints for ECR, STS, Secrets Manager, EKS, CloudWatch; traffic never leaves the VPC |
| EKS API endpoint | **Public, open to `0.0.0.0/0` by default** (`eks_public_access_cidrs`), private endpoint on as well; authentication still required (IAM + access entries) | GitHub-hosted runners have no fixed IPs, and the terraform-plan workflow reads the cluster layer's Helm releases through it (set your own /32 if you can do without that plan) | Private endpoint only; Terraform's in-cluster step runs from self-hosted runners in the VPC (or through a bastion/VPN); or the public endpoint limited to known CIDRs |
| Availability zones | 2 AZs | Enough for EKS and RDS subnet groups; nodes are few | 3 AZs |
| Ingress | **No load balancer by default**: the canary splits by replica count (as on kind), and the UIs use `kubectl port-forward`. Optional, stage 16 (`enable_alb`, built and tested offline, not yet run on EKS): one internet-facing ALB for the API only, **HTTP on port 80**, open only to `admin_cidrs` (Terraform and the chart refuse `0.0.0.0/0`) | One more IAM role; no Route 53 domain, so no ACM certificate and no HTTPS; one operator | ALB (or NLB) with TLS (ACM), WAF and SSO in front of the UIs and the API; exact canary weights; a private ALB for internal callers |
| Canary analysis | Prometheus queries over 3-minute windows, with minimum traffic (50 requests; 1,500 groups each side for the anomaly-rate ratio). Replay is the only traffic, so a canary waits for `scripts/replay.py`, run inside the cluster (inconclusive: paused). Without an ALB, "25%" with 2 replicas is 1 pod of 3 (about 33%) | No real users in the sandbox; no load balancer by default | Real traffic; exact weights (a load balancer or a service mesh); longer windows and more steps; business metrics and labelled-quality checks before 100% |
| Flow logs | None | Cost and the account's short life | VPC flow logs to S3 or CloudWatch |

## Compute

| Topic | What we do | Why | Production |
|---|---|---|---|
| Node size and count | 4 × t3.medium (platform) + 1 × t3.medium (training), On-Demand, fixed size | 9 instances at most, medium at most; no Spot | Larger nodes (m-class), Spot for training, autoscaling (Karpenter or Cluster Autoscaler) |
| maxPods | 30 per node (prefix delegation on), so allocatable memory stays ~3.2 GiB as rehearsed on kind | EKS's memory reservation grows with maxPods | The default for the instance type, sized by Karpenter |
| Persistent volumes | **None**: Prometheus on `emptyDir` with 6 h retention, Grafana stateless, Airflow logs in S3 | The EBS CSI driver isn't on the list | EBS (gp3) volumes for Prometheus, or remote-write to a managed store (Amazon Managed Prometheus, Thanos/Mimir) |
| EKS version | 1.37, `upgrade_policy = STANDARD` | Extended support isn't on the list | Pinned the same way; extended support only as a deliberate, budgeted choice |
| EKS logging and secret encryption | No control-plane logs; Kubernetes Secrets encrypted with EKS's default (AWS-owned key) | Cost and the account's short life | Control-plane audit logs to CloudWatch; envelope encryption with a customer-managed KMS key |

## Data

| Topic | What we do | Why | Production |
|---|---|---|---|
| RDS size | `db.t3.micro`, 20 GB gp3, single-AZ | Micro to medium, 50 GB at most, no provisioned IOPS | A larger class, Multi-AZ, storage autoscaling, Performance Insights |
| RDS backups and deletion | 1-day backups, no final snapshot, no deletion protection | The account is destroyed every session; nothing to keep ("rebuild, not restore") | 7–35 days of backups, a final snapshot, deletion protection, cross-region copies |
| Buckets and repositories | `force_destroy` on the S3 buckets, `force_delete` on ECR; noncurrent versions expire after 1 day | Tear-down must leave nothing | No force-destroy; longer version retention; replication for the model artifacts |
| Encryption keys | AWS-managed keys (SSE-S3, ECR AES256, RDS and Secrets Manager default keys) | Fewer moving parts in a short-lived account | Customer-managed KMS keys with key policies per data class |
| Secrets recovery | Secrets deleted with **no recovery window** | A new apply in the same account reuses the names at once | A 7–30 day recovery window |
| State bucket | One per account, created by a script, kept after tear-down | The account (and its bucket) disappears with the sandbox | A long-lived state account or Terraform Cloud, with a DynamoDB-free S3 lock (as here) and strict access |

## Identity and access

| Topic | What we do | Why | Production |
|---|---|---|---|
| Pod roles | `app_role_mode`: **`shared`** (one role for MLflow, the pipeline, the API and the monitor, scoped to our 4 buckets) or **`per_app`** (one role each, scoped to its buckets and actions). `scripts/eks_up.sh` counts the account's roles and recommends one | At most 10 IAM roles: shared is 6 of ours, per_app 9; with the ALB (stage 16, `enable_alb`) 7 and 10, the whole limit. Whether service-linked roles count isn't stated, so per_app may not fit next to EKS's, RDS's and Auto Scaling's (and, with the ALB, Elastic Load Balancing's) | `per_app` always: least privilege per workload |
| The deployer role | `github-terraform` has broad rights on EC2, EKS, RDS and ECR, and IAM rights limited to roles named `log-anomaly-*` and four managed policies | It creates the whole account's layer | A permissions boundary on every role it creates; separate plan (read-only) and apply roles; SCPs on the account |
| Plan and apply | You apply locally, with your own credentials; the terraform-plan workflow plans with `github-terraform`. That role keeps the deployer policy and trusts the `terraform-plan` and `terraform-apply` environments; the terraform-apply workflow (manual, typed confirmation, approved environment) shows how a team would apply, but isn't used here | One operator per sandbox, and the 10-role limit | Applies from a pipeline only, behind an approval: a read-only plan role and an apply role, each trusted by one environment; no one applies from a laptop |
| Cluster admins | Whoever applies (or the principals in `eks_admin_principal_arns`) and `github-terraform` (the plan reads the cluster layer's Helm releases) get `AmazonEKSClusterAdminPolicy` | One operator | Narrow access policies per team (namespace-scoped), break-glass admin only; the plan role read-only in the cluster |
| ESO's store | One ClusterSecretStore, limited to three namespaces (`mlflow`, `airflow`, `monitoring`); ESO's role reads only `log-anomaly/*` and the RDS master secret | One role for ESO within the limit | A SecretStore per namespace with its own role (or session tags), so a namespace can only read its own secrets |
| `db-setup`'s Secrets | The RDS master user's Secret (`rds-master`) sits in the `mlflow` namespace, next to the `db-setup` Job that uses it (both in the `mlflow` Application) | One Application per app we build; RDS has only its master user | Database users from a dedicated operator or the RDS IAM-auth path, run by the platform team; the master credential never in an app's namespace |
| ESO's admission webhook and cert controller | **Both off**: ESO runs as its controller only | Memory on t3.medium nodes; neither is needed to sync secrets | **Both on**: the webhook refuses invalid ExternalSecrets and SecretStores at apply time, and the cert controller rotates the webhook's TLS certificate |

## Delivery

| Topic | What we do | Why | Production |
|---|---|---|---|
| When AWS exists | Workflows that touch AWS skip while the `AWS_ACCOUNT_ID` repository variable is empty; it and `AWS_REGION` are set by hand each session and deleted at tear-down | A new account each session | A permanent account per environment, with its IDs in the environment's variables |
| First trust | `bootstrap-backend.sh` (the state bucket), then one Terraform root applied locally: the AWS layer and GitHub's OIDC trust together | GitHub can't reach an account before the OIDC trust exists, and an account lasts one session | The state bucket and the OIDC trust once per account, from an admin pipeline or an account vending process; the platform applied by a pipeline |
| Image tags | The tag is the last commit that changed an image input; after pushing, the images workflow writes it into `values-eks.yaml` (`scripts/set_image_tag.sh`) and **pushes the commit straight to main** as github-actions[bot] (`GITHUB_TOKEN`, `[skip ci]`); Terraform never passes it | main isn't protected in this one-person repository | main protected: the bot opens a pull request that a reviewer (or an auto-merge rule) merges; images deployed by immutable digest |
| Image signatures | Every pushed image is **signed with Cosign, keyless** (GitHub's OIDC identity, Fulcio and Rekor), and its SBOM attached and attested (next row), all stored in ECR; **nothing in the cluster verifies them** | A verifying admission controller is one more component on small nodes, and the sandbox has nothing else to trust | A policy controller (Sigstore policy-controller or Kyverno) admits only images signed by this repository's workflow on main, with an SBOM attestation |
| SBOM | The full Syft SBOM (SPDX JSON) is **attached to each image in ECR as an OCI referrer** (ORAS, pinned by digest), and a small Cosign attestation (`--type custom`) holds its sha256 and the referrer's digest; Rekor logs only that. ECR expires the referrer with its image (the lifecycle rule counts tagged images only). Verifying takes three steps (`docs/runbook-eks.md`, "Verify an image's signature and SBOM"). If ECR refuses the referrer, the fallback: images signed as now, the SBOM kept only as a workflow artifact (30 days) and scanned, no SBOM attestation | **An SBOM attestation of Airflow fails on the public Rekor log**: it uploads the whole SBOM, ~24 MB of SPDX JSON (~32 MB as a DSSE envelope; 3,363 packages, 14,912 files), and Rekor answered 502 three runs out of three, while the others (4 to 10 MB) pass. The trade-off: the SBOM's contents aren't in the public log (only its hash), and `cosign verify-attestation` no longer returns the SBOM itself | A private Rekor (or Rekor v2, which logs hashes only), or the same design with the referrer signed too; an admission policy that requires the attested SBOM; SBOMs fed to a vulnerability database (Dependency-Track) |
| Trivy gate | Fails on fixable CRITICAL for api and monitor; reports only for mlflow, airflow and pipeline | Those inherit upstream images whose fixes we can't make | A gate on every image, with exceptions recorded and reviewed |
| Airflow login | Airflow's **simple auth manager**, one admin user (password from Secrets Manager) | No identity provider in the sandbox | SSO (OIDC) through the FAB or Keycloak auth manager, roles from the identity provider's groups |
| Airflow's triggerer | **Not deployed**, so Airflow's UI shows the triggerer as unhealthy (red): **expected, by design**, not a fault | Our DAG has no deferrable tasks, and a triggerer pod costs memory on t3.medium nodes | A triggerer (2 replicas) once any task defers (sensors, async operators) |
| Argo CD's ApplicationSet controller | **0 replicas, on purpose**: the three Applications are plain Applications from one chart; no Dex and no notifications controller either | Memory on t3.medium nodes, and nothing generates Applications | ApplicationSets (one per environment or cluster) with their controller on; Dex or SSO; notifications to chat |
| Alerts | Alertmanager sends every alert to the monitor's webhook and to the SNS topic `log-anomaly-alerts`, mailed to one address (`alert_email`); it publishes with the shared app role (`sns:Publish` on that topic only), not a role of its own. SNS isn't named in the sandbox list's summary above: check the published list before the first apply | The 10-role limit; one operator to notify | A paging service (PagerDuty, Opsgenie) by severity, routes per team, a role per sender, a KMS-encrypted topic |
| Model pin | `api.modelVersion` in Git; no pods until it's set, so a new account's API is down (ApiDown fires) until the first promotion | The registry starts empty in every new account | The registry persists; the pin always names a version that exists |
