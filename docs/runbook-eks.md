# Runbook: the platform on EKS (Pluralsight Cloud sandbox)

One sequence brings a **new sandbox account** from nothing to the whole platform: VPC,
EKS, RDS, S3, ECR, Secrets Manager and the alerts topic from Terraform, then the cluster
layer from Terraform too (Argo CD, the add-ons and three Applications), and Argo CD
deploys what CI builds from Git, as rehearsed on kind. Tear-down removes it all except
the Terraform state bucket. Nothing is restored: a new account starts with an empty
registry ("rebuild, not restore", [design.md](design.md) section 6).

Who does what:
- **You, locally:** every change to AWS. One Terraform root,
  `terraform/environments/dev`, holds the whole AWS layer, GitHub's OIDC trust
  included, and the cluster layer; you apply it twice (`install_argocd = false`: the AWS
  layer; then `install_argocd = true`: the cluster layer). Also the data upload, the
  training trigger and promotion.
- **GitHub workflows**, through OIDC (no stored AWS keys): `images` builds, checks, scans,
  pushes and signs the images (the `github-build` role, which your first apply creates)
  and commits their tag to main; `terraform-plan` shows on each pull request what your
  next apply would change. `terraform-apply` exists to show how a team would apply; you
  don't use it.
- **The rule: Argo CD deploys what CI builds; Terraform installs everything else.**
  Terraform installs Argo CD, External Secrets Operator, `platform-base` (the namespaces,
  priority classes, `postgres.external` and the ClusterSecretStore),
  kube-prometheus-stack (with node-exporter and kube-state-metrics, and Alertmanager's
  SNS receiver), Argo Rollouts (charts pinned in `deploy/addons.yaml`; with
  `enable_alb`, stage 16, also the AWS Load Balancer Controller) and the three Argo CD
  Applications (`deploy/argocd/applications`). metrics-server is an EKS add-on.
- **Argo CD:** the three Applications, from Git: `log-anomaly` (the API, the monitor,
  their ServiceMonitors, our Prometheus rules and dashboards), `mlflow` (with its
  ExternalSecrets and the `db-setup` Job) and `airflow` (the official chart and its
  ExternalSecrets). Automated, with prune and self-heal. The image tag they deploy is in
  Git (`values-eks.yaml`, committed by `images`); Terraform passes only what Git can't
  know (registry, buckets, region, secret names).
- **External Secrets Operator (ESO):** copies the secrets from Secrets Manager into the
  namespaces that need them.
- **Alerts:** Alertmanager sends every alert to the monitor's webhook and to the SNS
  topic `log-anomaly-alerts`, which mails `alert_email`. The subject starts with the
  severity (`[CRITICAL] ApiDown FIRING`).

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
- **Once per repository, on GitHub:** the environments `build` (the images workflow's
  push) and, optionally, `terraform-plan` (Settings > Environments). `terraform-apply`
  only if you try that workflow (add yourself as a required reviewer).

## Start-up

Times in **bold** were measured in session 1 (12 Dec 2026); the others are estimates.

| # | Step | Who | What happens | Time |
|---|---|---|---|---|
| 1 | `scripts/eks_up.sh` | you, locally | Checks the identity and region; creates the state bucket `log-anomaly-<account-id>-tfstate` and runs `terraform init` (`terraform/bootstrap-backend.sh`); prints the next steps (no account ID or ARN on screen) | ~1 min |
| 2 | `terraform.tfvars` | you, locally | Copy `terraform/environments/dev/terraform.tfvars.example` and fill it in: `region`, `app_role_mode = "shared"`, `github` (owner, repo and their numeric IDs from `https://api.github.com/repos/<owner>/<repo>`), `alert_email` (where alerts are mailed; personal: only in this gitignored file), `install_argocd = false`, `repo_url`, `enable_alb = false` (stage 16 only: then also `admin_cidrs`). **No account ID anywhere:** the account comes from your credentials at apply time, and whoever runs the apply becomes the cluster admin (an assumed-role session counts as its role). `eks_admin_principal_arns` only to name other admins (yourself included) | ~5 min |
| 3 | **First apply** (`install_argocd = false`): `terraform -chdir=terraform/environments/dev apply` | you, locally | The whole AWS layer: network, EKS with add-ons and 5 nodes (maxPods 30), RDS, S3, ECR, IAM, the Secrets Manager secrets (values generated, never in state), the SNS topic and its email subscription, and GitHub's OIDC provider with `github-terraform` and `github-build`. No Argo CD yet | **~20 min** (EKS ~10, nodes ~4, RDS in parallel) |
| 4 | **Confirm the alerts subscription** | you, by email | AWS mails `alert_email` "AWS Notification - Subscription Confirmation": click *Confirm subscription*. Until then the subscription is "pending confirmation" and nothing is mailed. Check: `aws sns list-subscriptions-by-topic --topic-arn "$(terraform -chdir=terraform/environments/dev output -raw alerts_topic_arn)"` (a `SubscriptionArn` that isn't `PendingConfirmation`) | ~1 min |
| 5 | **Set `AWS_ACCOUNT_ID`** (and `AWS_REGION`) | you, on GitHub | Repository variables (Settings > Secrets and variables > Actions > Variables): `AWS_ACCOUNT_ID` (`aws sts get-caller-identity --query Account --output text`: the only place the account ID is written down), `AWS_REGION`. A set `AWS_ACCOUNT_ID` is what turns the workflows' AWS steps on | ~2 min |
| 6 | **images**: Run workflow on main | workflow | For each of the 5 images: hadolint, build, its checks, Trivy, a Syft SBOM; then push to ECR as `github-build`, sign with Cosign (keyless), attach the SBOM to the image in ECR (ORAS) and attest its sha256 (Cosign); then **commit the tag** to `values-eks.yaml` and the Airflow values on main (`[skip ci]`, as github-actions[bot]). Pull main afterwards | **3 min 38 s** (layers cached; a cold build takes longer) |
| 7 | **Second apply** (`install_argocd = true` in `terraform.tfvars`): `terraform -chdir=terraform/environments/dev apply` | you, locally | In order: Argo CD, ESO, `platform-base`, kube-prometheus-stack (Alertmanager's SNS receiver gets the topic and region from Terraform), and Argo Rollouts, then the three Applications (with what Git can't know: registry, buckets, region, secret names) | 10–15 min |
| 8 | Sync | Argo CD | The 3 Applications, `log-anomaly`, `mlflow` and `airflow`, side by side (no waves). ESO syncs each namespace's secrets, and `db-setup` (a sync hook in `mlflow`) creates the `mlflow` and `airflow` databases and users on RDS; MLflow's and Airflow's migrations retry until it has | **ESO and `db-setup`: under 2 min after the apply**; all Synced/Healthy: 5–10 min (image pulls from ECR) |
| 9 | **Remove the previous account's kubeconfig entries** (once per new account) | you, locally | The context `log-anomaly-eks` keeps its name across accounts, but its cluster entry names the old account's cluster ("no such host"). `scripts/eks_ports.sh` now refreshes it on every run, but the old cluster and user entries stay behind; remove them (`kubectl config get-users` needs kubectl 1.26+):<br>`kubectl config delete-context log-anomaly-eks`<br>`kubectl config get-clusters \| grep ':cluster/log-anomaly$' \| xargs -r -n1 kubectl config delete-cluster`<br>`kubectl config get-users \| grep ':cluster/log-anomaly$' \| xargs -r -n1 kubectl config delete-user` | ~1 min |
| 10 | `scripts/eks_ports.sh` | you, locally | Refreshes the kubeconfig context `log-anomaly-eks` on every run (`aws eks update-kubeconfig`) and prints the account its cluster is in: check it's this session's account. Then port-forwards Argo CD (8081), MLflow (5000), Airflow (8080), Grafana (3000), Prometheus (9090), the API (8000) and the monitor (8090, its port 8080) to 127.0.0.1 (a namespace not there yet is skipped and named). A forward breaks when its pod is replaced (a rollout, a drain, Argo CD's self-heal): then `scripts/eks_ports.sh --restart`, which stops only this script's own forwards and starts them again. Passwords: `scripts/eks_ports.sh --passwords` | ~1 min |
| 11 | `scripts/eks_up.sh data` | you, locally | `dvc push` of `data/raw` only (1.6 GB) to the account's DVC bucket | 3–10 min (upload) |
| 12 | Trigger `log_anomaly_training` with `{"git_ref": "main"}` | you, in Airflow | All four stages run on the training node: a stage is skipped only when it's up to date *and* its outputs are in the account's DVC bucket, which is empty in a new account. v1 registered as `challenger`. **Before the run-or-skip remote check (stage 9), a new account needed `{"force_all": true}`**: without it every stage was skipped in ~3 s and nothing was registered; `force_all` still works | **8 min 26 s** (stage 9: split 1 min 35 s, parse 1 min 52 s, features 3 min 16 s, train 28 s, register 11 s) |
| 13 | Nothing to do: v1 is pinned in Git (`api.modelVersion: 1` in `values-eks.yaml`) | the API | Its pods have been retrying since the sync (backoff up to 2 min, not ready meanwhile: `/health/ready` says `retrying` and why); they load v1 once it's registered, with no restart. Until then ApiDown fires (expected: you get its email) | ≤ 2 min after step 12 |
| 14 | `champion` → v1 | the reconcile CronJob | Within 2 minutes of the pods serving v1 (both `api-stable` and `api-canary` report it), it points `champion` at v1. Check: `kubectl -n log-anomaly logs job/$(kubectl -n log-anomaly get jobs -o name \| tail -1 \| cut -d/ -f2)`. No `promote.py` on EKS: it is for the local Compose stack | ≤ 2 min |

Total to a serving API: about **1.5 hours**, most of it EKS creation and the first
training run.

## The API

Through `scripts/eks_ports.sh`, at `http://127.0.0.1:8000`. There is no `/docs` (the
OpenAPI UI is turned off).

| Route | What |
|---|---|
| `GET /health/live` | the process is up (the liveness probe) |
| `GET /health/ready` | 200 only once the assigned model version is loaded (the readiness probe); 503 with the reason otherwise |
| `GET /info` | the app's version and commit, the assigned and loaded model (version, run, parser, threshold, load time) |
| `GET /metrics` | Prometheus metrics (requests, latency, scores, unknown lines, by model version and source) |
| `POST /detect` | score groups of log lines: `{"source": "hdfs_replay", "groups": [{"id": "blk_...", "lines": ["..."]}]}`; each result carries the model version |

## Model release (stage 12)

Git is the gate; the registry follows production.

1. **Propose:** with MLflow forwarded (`scripts/eks_ports.sh`),
   `scripts/propose_model.sh N` checks that vN exists and passed the gates
   (`gate_result=pass` on the version and its run), edits only `api.modelVersion` in
   `values-eks.yaml`, and prints the commit and push to make. It never commits, pushes or
   opens a PR. A demo version (`scripts/demo_bad_model.py`) needs `--allow-demo`.
2. **Review and merge** the PR on GitHub.
3. **The canary:** Argo CD syncs and the `api` Rollout starts. Steps: 25% → analysis →
   50% → analysis → 100%, about 8.5 minutes on kind. The split is by pod count (on kind
   and, by default, on EKS): with 2 replicas, "25%" is 1 canary pod next to 2 stable
   ones (about 33% of the traffic), "50%" is 1 and 1. With an ALB (stage 16, below) the
   weights are exact.
4. **The analysis** (AnalysisTemplate `api-canary`, the canary's pods only, 2
   measurements a minute apart after 3 minutes, over 3-minute windows): 5xx rate under
   1%; p95 `/detect` latency under 250 ms for requests of ≤ 50 groups (the SLO); anomaly
   rate within ⅓–3× the stable pods'; unknown-line rate at most 0.5 points above the
   stable's. **Too little traffic** (under 50 requests, or 1,500 groups on either side) is
   inconclusive: the Rollout **pauses**; it never passes by default. Drive traffic
   **from inside the cluster**, through the `api` Service, so that it reaches every pod
   (each request opens a new connection, which kube-proxy spreads). Not through
   `eks_ports.sh`: a port-forward sends everything to one pod, so the canary would get
   all of it or none. A throwaway pod in the monitor's image, as tested on kind:

   ```bash
   IMG=$(kubectl -n log-anomaly get deploy monitor -o jsonpath='{.spec.template.spec.containers[0].image}')
   kubectl -n log-anomaly run replay --image="$IMG" --restart=Never \
     --overrides='{"spec":{"nodeSelector":{"pool":"platform"},"containers":[{"name":"replay","image":"'"$IMG"'","command":["sleep","infinity"],"resources":{"requests":{"cpu":"100m","memory":"256Mi"},"limits":{"cpu":"1","memory":"1Gi"}}}]}}'
   kubectl -n log-anomaly wait --for=condition=Ready pod/replay
   kubectl -n log-anomaly exec replay -- mkdir -p /tmp/r/scripts /tmp/r/data/splits
   (cd data/splits && kubectl -n log-anomaly cp heldout.log replay:/tmp/r/data/splits/heldout.log \
     && kubectl -n log-anomaly cp blocks.csv replay:/tmp/r/data/splits/blocks.csv)
   kubectl -n log-anomaly cp scripts/replay.py replay:/tmp/r/scripts/replay.py
   kubectl -n log-anomaly exec replay -- sh -c 'cd /tmp/r && python scripts/replay.py --url http://api:8000 --blocks 40000 --batch 25 --rate 2'
   kubectl -n log-anomaly delete pod replay   # when done
   ```

   (Git Bash: prefix with `MSYS_NO_PATHCONV=1`.) 2 requests a second of 25 blocks give
   the canary about 90 requests and 2,250 groups per 3-minute window at "25%".
5. **Champion:** once the Rollout is fully promoted, the reconcile CronJob (every 2
   minutes) points `champion` at the new version and tags it with `previous_champion`.
   During a canary or after an abort it changes nothing.

**Reading a Rollout:**

```bash
kubectl -n log-anomaly get rollout api                 # DESIRED/CURRENT/UP-TO-DATE/AVAILABLE
kubectl -n log-anomaly describe rollout api            # Status (Progressing, Paused, Degraded, Healthy), step, events
kubectl -n log-anomaly get analysisruns                # Successful, Failed, Inconclusive, Running
kubectl -n log-anomaly describe analysisrun <name>     # each metric's measurements and values
kubectl -n log-anomaly get pods -L rollouts-pod-template-hash
curl -s 127.0.0.1:8000/info                            # through eks_ports.sh: the version served
```

`Paused` with an Inconclusive AnalysisRun means not enough traffic: replay, then resume
(below). `Degraded` means aborted: all traffic is back on the stable pods.

**By hand** (Argo Rollouts' `kubectl argo rollouts` plugin isn't installed; these patch the
Rollout's status the same way):

```bash
# abort: traffic back to stable now, canary pods scaled down
kubectl -n log-anomaly patch rollout api --subresource=status --type merge -p '{"status":{"abort":true}}'
# resume a paused rollout (after an inconclusive analysis), or retry after an abort
kubectl -n log-anomaly patch rollout api --type merge -p '{"spec":{"paused":false}}'
kubectl -n log-anomaly patch rollout api --subresource=status --type merge -p '{"status":{"pauseConditions":null,"abort":false}}'
```

**Roll back:** `git revert` the PR's commit (another PR). It runs as a canary like any
release; `champion` follows once it completes. After an abort, revert too: Git still
pins the version that failed, and the Rollout stays Degraded until Git changes.

**A model that never loads** (its run didn't pass the gates, or it can't be downloaded):
the canary pods stay not ready, retrying; Argo Rollouts aborts at the progress deadline
(10 minutes). The API never serves a version that didn't pass the gates.

### Release a new model on EKS: the checklist

What session 4 did, in order (stage 13 follows it to release v2). Each step is
described above; MLflow, Airflow and the API through `scripts/eks_ports.sh`.

1. **Merge the code change** (if there is one). Anything under `src/` is an image input:
   the images workflow builds, signs and commits a new tag, and that **image rolls out
   as its own canary first, still on the current model**. Keep the in-cluster replay
   running for it (below), and let it reach Healthy before going on.
2. **Train:** trigger `log_anomaly_training` with `{"git_ref": "main"}`. The train stage
   reruns by itself when one of its dependencies changed (the training and model code,
   features, parser, `params.yaml`'s `train`: see `dvc.yaml`); otherwise add
   `"force_train": true`. Expected: a new version `N`, alias `challenger`, every gate
   passing (`gate_result=pass`). A tie with the champion's held-out F1 passes.
3. **Propose:** `scripts/propose_model.sh N` → commit and push its one-line change →
   PR → merge.
4. **Traffic, before the first analysis** (3 minutes after the canary starts): the
   in-cluster replay pod (the commands in step 4 above, `--rate 2`; on Git Bash,
   `MSYS_NO_PATHCONV=1`). It must reach every pod: never through a port-forward.
5. **Watch:** `kubectl -n log-anomaly get rollout api` and `get analysisruns` (each
   step: 25% → analysis → 50% → analysis → 100%; about 8.5 minutes on kind).
   - **Inconclusive** (Paused, too little traffic): check the replay is running, then
     resume with the two `patch` commands under "By hand".
   - **Failed** (Degraded): the canary is aborted and the stable pods serve everything;
     `git revert` the PR.
6. **Done:** Healthy, `curl -s 127.0.0.1:8000/info` shows vN. Within 2 minutes (the
   reconcile CronJob's period) `champion` = N, with the version tag `previous_champion`
   naming the one before. Then stop the replay pod.

### Stage 16 (optional): the canary's weights on an ALB

**Built and tested offline, not yet run on EKS.** `enable_alb = true` (and `admin_cidrs
= ["<your-ip>/32"]`, personal: only in `terraform.tfvars`) adds the AWS Load Balancer
Controller (chart pinned in `deploy/addons.yaml`), its IAM role through Pod Identity
(7 roles shared, 10 per_app: the sandbox's whole limit; the first ALB may also create
Elastic Load Balancing's service-linked role), and passes `trafficRouting: alb` and the
ALB's inbound CIDRs to the Application. The API then gets one internet-facing ALB, HTTP
on port 80, open only to `admin_cidrs`; the canary's weights are exact (`api-stable` and
`api-canary` target groups). Replay goes through the ALB from an address in
`admin_cidrs`:
`python scripts/replay.py --url "http://$(kubectl -n log-anomaly get ingress api -o jsonpath='{.status.loadBalancer.ingress[0].hostname}')" --blocks 40000 --batch 25 --rate 2`.

What the offline tests cover: the chart's Rollout, Ingress and annotations, the refusal of
an empty or open CIDR list (chart and Terraform), the role, release and Pod Identity
association in `terraform test`, and the budget with the controller counted. The EKS run
for this stage is planned as: one good-model canary through the ALB (25 → 50 → 100,
analysis passing, `champion` moved by the reconciler), then `scripts/eks_down.sh` (the
Ingress and the ALB deleted first, then everything). The abort, the inconclusive pause
and the rollback are proven on kind only
([results](results/2026-12-13-stage12-kind/README.md)).

## After start-up: replay, parity and failure tests

What stage 9 ran ([results](results/2026-12-12-stage9-eks/README.md)); each takes a few
minutes.

1. **Replay and parity.** Download the served version, replay 2,000 held-out blocks, and
   compare 200 of them with a local scoring of the same model:

   ```bash
   MLFLOW_TRACKING_URI=http://127.0.0.1:5000 mlflow artifacts download \
     --artifact-uri "models:/log-anomaly-detector/1" --dst-path .replay/model-v1-eks
   python scripts/replay.py --port 8000 --blocks 2000 \
     --compare-model .replay/model-v1-eks --compare-blocks 200
   ```

   Expect 0 failed, 0 unknown lines, and `parity ... ok`: every score within 1e-9 of the
   local one. A verdict that differs on a block whose score equals the threshold is a
   **boundary tie** (listed, not a failure): this laptop and an EKS node can round the
   last bit differently, and a block is flagged only when its score is strictly above the
   threshold (stage 9: 3 of 200). A score off by more than 1e-9, or a verdict that differs
   away from the threshold, is a real mismatch: exit code 1.
2. **Self-heal.** `kubectl -n log-anomaly delete deployment api`: Argo CD recreates it at
   once; both pods ready in ~16 s (the API is down meanwhile: the Deployment itself was
   deleted). Then `scripts/eks_ports.sh --restart`.
3. **Drift revert.** `kubectl -n log-anomaly scale deploy/api --replicas=3`: Argo CD puts
   it back to Git's 2.
4. **Node drain, with an in-cluster probe** (`/health/ready` every second, from a pod, so
   the port-forward isn't in the path):

   ```bash
   kubectl -n log-anomaly run probe --image=curlimages/curl --restart=Never --command -- \
     sh -c 'while true; do printf "%s " "$(date +%T)"; curl -s -o /dev/null -w "%{http_code}\n" --max-time 2 http://api:8000/health/ready; sleep 1; done'
   kubectl -n log-anomaly get pods -o wide            # pick a node with one API pod
   kubectl drain <node> --ignore-daemonsets --delete-emptydir-data
   kubectl -n log-anomaly logs probe | grep -vc " 200$"   # expect 0
   kubectl uncordon <node>; kubectl -n log-anomaly delete pod probe
   ```

   The other API pod keeps serving while the evicted one is rescheduled (stage 9: 0
   non-200).
5. **Alerts by email.** A corrupted replay (a SIMULATION), then a clean one:

   ```bash
   python scripts/replay.py --port 8000 --blocks 12000 --skip 20000 --rate 1 --corrupt-rate 0.3
   python scripts/replay.py --port 8000 --blocks 25000 --skip 32000 --rate 1
   ```

   `UnknownLineRateHigh` and `FeatureDriftDetected` fire and are mailed
   (`[WARNING] UnknownLineRateHigh FIRING`), then each is mailed again as RESOLVED.
   **They clear at different speeds, by design:**
   - **unknown lines** are a Prometheus rate over **5 minutes**: once the clean replay
     starts, the corrupted lines leave the rate within 5 minutes, plus the rule's 2-minute
     `for`;
   - **drift** is computed by the monitor over its **15-minute window** of captured
     requests: the corrupted records must all leave the window first, so it resolves
     about 15 minutes after the corruption stopped.

   Only `warning` and `critical` alerts are mailed. `info` alerts (for example the
   chart's `CPUThrottlingHigh`) go to the monitor's webhook only; `Watchdog` and
   `InfoInhibitor` go nowhere.

### Which namespace sees which secret

Secrets Manager holds one secret per value, under the prefix `log-anomaly/`; RDS manages
the master user's own secret. ESO reads them through EKS Pod Identity (a role that may read
only `log-anomaly/*` and the RDS master secret), and its ClusterSecretStore (Terraform,
`platform-base`) serves only the namespaces below. Each app's ExternalSecrets come with its
Application (Grafana's with `platform-base`: kube-prometheus-stack needs it first).

| Namespace | Kubernetes Secret | Keys | From (Secrets Manager) |
|---|---|---|---|
| `mlflow` | `mlflow` | `MLFLOW_BACKEND_STORE_URI` (TLS required) | `mlflow-db-password` |
| `mlflow` | `rds-master` (for `db-setup`) | username, password | the RDS-managed master secret |
| `mlflow` | `db-app-passwords` (for `db-setup`) | mlflow, airflow | `mlflow-db-password`, `airflow-db-password` |
| `airflow` | `airflow-metadata` | connection, async-connection (TLS required) | `airflow-db-password` |
| `airflow` | `airflow-fernet-key` | fernet-key | `airflow-fernet-key` |
| `airflow` | `airflow-jwt-secret` | jwt-secret | `airflow-jwt-secret` |
| `airflow` | `airflow-api-secret-key` | api-secret-key | `airflow-api-secret-key` |
| `airflow` | `airflow-admin` | password | `airflow-admin-password` |
| `monitoring` | `grafana-admin` | admin-user, admin-password | `grafana-admin-password` |
| `log-anomaly`, `argocd`, `external` | none | | |

Airflow's **task pods get no secret at all**: their pod template carries no database
credentials (they talk to the API server only), and they reach S3 through Pod Identity.
Alertmanager needs no secret either: it signs its SNS calls as its pod's role (Pod
Identity gives `monitoring/kube-prometheus-stack-alertmanager` the app role, which may
`sns:Publish` on the alerts topic only).

## When a step fails

Fix the cause (a small PR to main if it's in the repo), then re-run the same step: every
step can be re-run, and `terraform apply` picks up where it stopped. **Never probe what
the sandbox allows** (no `--dry-run`, no "try and see"): Pluralsight suspends the lab for
that.

| Step | Symptom | What to do |
|---|---|---|
| 1 | `create-bucket` fails | Are you signed in to the sandbox (`aws sts get-caller-identity`), in an allowed region? |
| 3, 7 | a validation error | A value outside the sandbox's list (instance type, DB class, region, node count, volume size, role count), a missing input (`github`; `repo_url` for the second apply), a malformed `alert_email`, or an `sts` session ARN in `eks_admin_principal_arns` (remove the line: the default is you). |
| 3, 7 | the warning "isn't in eks_admin_principal_arns" | You listed admins without yourself: add your role or user ARN, or remove `eks_admin_principal_arns` (the default makes whoever applies the admin), then apply again; otherwise the second apply can't install Argo CD. |
| 3 | `UnsupportedAvailabilityZoneException` | Change the zone IDs (`local.az_ids` in `main.tf`) in a PR. |
| 3 | node group `CREATE_FAILED` | `aws eks describe-nodegroup --cluster-name log-anomaly --nodegroup-name platform` (health issues); often the CNI add-on: `aws eks describe-addon --cluster-name log-anomaly --addon-name vpc-cni`. |
| 3 | an add-on stuck `DEGRADED` | coredns and metrics-server need Ready nodes; apply again. |
| 3, 7 | AccessDenied, or the lab is suspended | Stop. Don't retry to see what's allowed; compare what was refused with the sandbox's list. |
| 4 | no confirmation mail | The spam folder; `alert_email` in `terraform.tfvars`; `terraform output alerts_email_subscribed` (`false`: no address was set). A subscription left unconfirmed for 3 days expires: apply again to recreate it. |
| 6 | only the build jobs run (no push, no tag commit) | The repository variable `AWS_ACCOUNT_ID` isn't set, or the run isn't on main. |
| 6 | `Could not assume role with OIDC` | The variables (`AWS_ACCOUNT_ID`, `AWS_REGION`), the `build` environment, or `github` in `terraform.tfvars` names another repository. |
| 6 | hadolint fails | Fix the Dockerfile; a justified exception is an inline `# hadolint ignore=<rule>` with its reason. |
| 6 | Trivy fails (api or monitor) | A fixable CRITICAL: update the base image or the package in a PR. A tag already in ECR is skipped (tags are immutable). |
| 6 | the tag commit is refused | main has branch protection: switch the `tag-commit` job to open a pull request (the comment in `images.yml` says where), or run `scripts/set_image_tag.sh <tag>` in a PR. |
| 7 | a Helm release times out (Argo CD, ESO, kube-prometheus-stack, Argo Rollouts) | `kubectl -n <namespace> get pods` and the pending pod's events; kube-prometheus-stack waits for `grafana-admin` (ESO: `kubectl -n monitoring describe externalsecret grafana-admin`). Apply again. |
| 7 | `... exists and cannot be imported into the current release` | A namespace, CRD or cluster role left from an earlier install or a half-finished destroy: delete it, apply again. |
| 8 | an app stays Progressing or Degraded | Argo CD UI (`scripts/eks_ports.sh`) or `kubectl -n argocd get applications`, then the app's pods: `ImagePullBackOff` means the tag in `values-eks.yaml` isn't in ECR (did step 6 push, and did you pull its tag commit?); Pending pods: `scripts/check_budget.py --live --env eks`. |
| 8 | an ExternalSecret `SecretSyncedError` | `kubectl -n <ns> describe externalsecret <name>`; ESO's logs (`kubectl -n external-secrets logs deploy/external-secrets`). AccessDenied: the ESO role or its Pod Identity association. |
| 8 | `db-setup` Job fails (namespace `mlflow`) | Its logs: RDS unreachable (the security group) or `rds-master` not synced yet (it retries). |
| 8 | alerts reach the monitor but no mail | The subscription isn't confirmed (step 4), or Alertmanager can't publish: `kubectl -n monitoring logs alertmanager-kube-prometheus-stack-alertmanager-0 -c alertmanager \| grep -i sns` (AccessDenied: the Pod Identity association of `kube-prometheus-stack-alertmanager`, or the `alerts-publish` policy). |
| 10 | `no such host` (or the account printed isn't this session's) | The context points at the previous account's cluster: you're signed in to the wrong account, or step 9 was skipped and the refresh failed. Check `aws sts get-caller-identity`, do step 9, run `scripts/eks_ports.sh` again. |
| 10, after | a UI or the API stops answering (`connection refused`, `lost connection to pod`) | Its pod was replaced: `scripts/eks_ports.sh --restart`. |
| 7 | Cosign fails (`sign` or `attest`: a Fulcio or Rekor error) | Each is tried 3 times (15 s, then 45 s apart). If all fail, re-run the failed jobs: an image already pushed but not signed and attested is signed then (the check verifies the signature, the SBOM attestation and the SBOM referrer it names, not just the tag). |
| 7 | `oras attach` fails (ECR refuses the referrer, e.g. `405 Method Not Allowed`) | Not retried: ECR errors aren't transient. Re-running won't help; see "SBOM" in `docs/sandbox-tradeoffs.md` (the fallback: signatures only, the SBOM kept as a workflow artifact). |
| 11 | S3 AccessDenied | Your local credentials expired: sign in again. |
| 12 | every stage skipped in ~3 s, nothing registered | The DVC remote check didn't run (a branch from before it), or the outputs really are in the bucket: trigger with `{"git_ref": "main", "force_all": true}`. |
| 12 | rejected: `reproducibility` | The run's only uncommitted changes must be pipeline output (`dvc.lock`, DVC outputs); anything else (a code change) is rejected by design: commit, then retrain. |
| 12 | a task fails | Its log in Airflow (stored in the `airflow-logs` bucket); `kubectl -n airflow get pods` while it runs. |

## Tear-down

| # | Step | Who | What happens | Time |
|---|---|---|---|---|
| 1 | `scripts/eks_down.sh` | you, locally | With an ALB (stage 16): turns off sync on `log-anomaly`, deletes the API's Ingress and waits until the controller has deleted the ALB (its network interfaces would block deleting the VPC). Then deletes the three Applications and waits until Argo CD has removed what they deployed; `terraform destroy` of the whole root (buckets and repositories are emptied: `force_destroy`; secrets deleted without a recovery window; the SNS topic and subscription; GitHub's OIDC trust included); lists anything still tagged `project=log-anomaly` (the tag index lags a few minutes) and counts the instances (expect 0) | 15–25 min |
| 2 | Delete the `AWS_ACCOUNT_ID` repository variable | you, on GitHub | The AWS steps skip from now on | — |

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

Five workflows. You apply the infrastructure locally; the application's tests are in
`tests/`, the infrastructure's in `infra_tests/`.

| Workflow | Triggers | What it runs | Permissions | AWS |
|---|---|---|---|---|
| `tests` | pushes to any branch but main; pull requests | Each job only when its own files changed (`scripts/ci/changed.py`). **app:** pre-commit, `pytest tests`. **deploy:** helm lint, the resource budget (kind and eks, node-exporter and kube-state-metrics included), promtool (config, rules, rule tests), amtool (compose's config and kube-prometheus-stack's for kind and eks; on eks, which receivers each kind of alert reaches), `pytest infra_tests/deploy` (values, dashboards, alerts). **repo:** `pytest infra_tests/repo` (script modes, the workflows' rules), shellcheck, actionlint | `contents: read` | none |
| `terraform-checks` | pull requests changing `terraform/` (or its tests, or the workflow) | `terraform fmt`, `validate`, `terraform test` (mocked providers), tflint, `pytest infra_tests/terraform` | `contents: read` | none |
| `terraform-plan` | pull requests changing `terraform/` (or `scripts/ci/tf_env.sh`, or the workflow); manual | `terraform plan` with the inputs of your last apply (read from the state), never an apply, no state lock; skipped while `AWS_ACCOUNT_ID` is empty, or before the first apply | `contents: read`, `id-token: write` | `github-terraform`, environment `terraform-plan` |
| `terraform-apply` | manual only: `action` (apply or destroy) and a typed confirmation (`apply dev`) | `terraform apply` or `destroy` with the inputs of your last local apply (destroy deletes the Applications first). How a team would run it; here you apply locally | `contents: read`, `id-token: write` (apply job); none (confirm job) | `github-terraform`, environment `terraform-apply` (you approve) |
| `images` | pull requests changing an image input; pushes to main changing one; manual | For each image: hadolint, build, its checks, Trivy, Syft SBOM (artifact). Pull request: that only. On main, while `AWS_ACCOUNT_ID` is set: push to ECR, Cosign keyless signature, the SBOM attached to the image in ECR as an OCI referrer (ORAS) and a Cosign attestation of its sha256 (3 tries each for Cosign; an image pushed earlier but not verified as signed, attested and with its SBOM is signed on a re-run), then the tag commit to main | `contents: read`; `id-token: write` (publish); `contents: write` (tag-commit only) | publish only: `github-build`, environment `build` |

An image input is any file outside `docs/`, `deploy/`, `monitoring/`, `scripts/`,
`.github/`, `terraform/` and `infra_tests/` (plus the image scripts and the workflow
itself): the same rule as the image tag (`scripts/image_tag.sh`). So the tag commit
(`deploy/` only, pushed with `GITHUB_TOKEN`, whose pushes start no workflow, and marked
`[skip ci]`) can't start `images` again; `infra_tests/repo` checks it.

Every action is pinned by commit SHA and every tool image by digest, top-level
permissions are empty, each job asks only for what it uses, and no workflow uses a
stored secret. `AWS_ACCOUNT_ID` and `AWS_REGION` come from repository variables, set
each session and never from Git. `AWS_ACCOUNT_ID` is also the on/off switch: while it's
empty, every AWS step is skipped; delete it at tear-down.

To run every test locally: `pytest tests infra_tests`.

### Verify an image's signature and SBOM

Each image in ECR has a Cosign signature, its full Syft SBOM (SPDX JSON) attached as an
OCI referrer, and a Cosign attestation holding the SBOM's sha256 (`sbomSha256`) and the
referrer's digest (`sbomReferrer`). Rekor logs the signature and that small attestation,
not the SBOM. To check one image (Cosign v3, `jq`, Docker running; ORAS from the image the
workflow pins):

```bash
REGISTRY=<account-id>.dkr.ecr.<region>.amazonaws.com    # this session's; never in Git
REPO=log-anomaly/airflow
DIGEST=$(aws ecr describe-images --repository-name "$REPO" --image-ids imageTag=<tag> \
  --query 'imageDetails[0].imageDigest' --output text)
REF="$REGISTRY/$REPO@$DIGEST"
ORAS_IMAGE=$(sed -n 's/^  ORAS_IMAGE: //p' .github/workflows/images.yml)
mkdir -p "$HOME/.oras" sbom
# on Git Bash (Windows): prefix docker with MSYS_NO_PATHCONV=1, and use $(pwd -W) and
# $(cygpath -w "$HOME") for the two mounts
oras() { docker run --rm -i -v "$HOME/.oras:/root/.docker" -v "$PWD:/workspace" "$ORAS_IMAGE" "$@"; }
aws ecr get-login-password | oras login --username AWS --password-stdin "$REGISTRY"
verify=(--certificate-identity-regexp '^https://github\.com/<owner>/<repo>/\.github/workflows/images\.yml@refs/heads/main$'
        --certificate-oidc-issuer https://token.actions.githubusercontent.com)

# 1. the signature, and the attestation: prints sbomSha256 and sbomReferrer
cosign verify "${verify[@]}" "$REF" >/dev/null && echo "signature OK"
cosign verify-attestation --type custom "${verify[@]}" "$REF" \
  | jq -s 'last | .payload | @base64d | fromjson | .predicate
           | if has("Data") then .Data | fromjson else . end'
# 2. the image's SBOM referrers; pull the attested one
oras discover --artifact-type application/spdx+json "$REF"
oras pull "$REGISTRY/$REPO@<sbomReferrer>" -o sbom
# 3. its sha256 must equal sbomSha256
sha256sum sbom/airflow.spdx.json
rm -rf "$HOME/.oras"    # the ECR login
```

A re-run after a failed attestation attaches the SBOM again, so an image can have more
than one SBOM referrer: the attested one (`sbomReferrer`) is the one to trust.

## What runs where

- **Terraform** ([terraform/](../terraform/)): `bootstrap-backend.sh` and one root,
  `environments/dev`, both applied by you, wiring the modules `github-oidc`,
  `network`, `eks`, `rds`, `storage`, `ecr`, `secrets`, `iam`, `alerts` and `cluster`
  (the in-cluster layer: Argo CD, ESO, `platform-base`, kube-prometheus-stack, Argo
  Rollouts and the Applications, with the same charts and values `scripts/kind_up.sh`
  installs on kind).
  Validations refuse what the sandbox doesn't allow; `terraform test` checks them offline.
- **Argo CD** syncs the three Applications of
  [deploy/argocd/applications/](../deploy/argocd/applications/) with `env=eks`: the same
  charts as kind, with `values-eks.yaml` / `eks.yaml` holding the differences, the image
  tag included (committed by `images`). Terraform gives them only what Git can't know
  (registry, buckets, region, secret names). The served model version is pinned in Git.
- **S3** through EKS Pod Identity (`app_role_mode`: one shared role, or one per app);
  **RDS** at `postgres.external` (an ExternalName), TLS required; **no persistent volumes**;
  Airflow's task logs in the `airflow-logs` bucket; **SNS** for alerts, published by
  Alertmanager with the app role (no role of its own).
