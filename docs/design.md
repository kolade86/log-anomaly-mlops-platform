# Project 2: Log Anomaly Detection on an Open-Source MLOps Platform

*High-level overview, v4: what we're building, how, and with what. Based on the MLOps Transition Plan (v5), Phase 1, Capstone B, with the agreed platform changes (v2) implementation details (v3) and the stage 0 sandbox findings (v4).*

---

## 1. In plain words

We build a **production-style, open-source MLOps platform on Kubernetes**, and run log anomaly detection on it as the workload.

The model is deliberately simple (Isolation Forest). The achievement is the platform around it: **automation, security, reproducibility, observability, scalability and reliability.** Versioned data, tracked experiments, an orchestrated and gated pipeline, a registry with human promotion, GitOps deployment, canary releases, rollback, monitoring and SLOs.

| | Project 1: NYC Taxi | Project 2: Log Anomaly |
|---|---|---|
| Stack | AWS-native (SageMaker) | **open-source on EKS** (MLflow, Airflow, DVC, Argo CD) |
| Problem | forecasting | anomaly detection (unsupervised) |
| Data | tidy tables | **unstructured text** (log lines) |
| Serving | managed SageMaker endpoint | **our own FastAPI image, canary rollouts** |
| Deployment | Lambda on approval | **GitOps: Argo CD + Argo Rollouts** |
| Monitoring | Lambdas + CloudWatch | **Prometheus, Grafana, Evidently, Alertmanager** |
| Where it runs | AI sandbox | **laptop → local Kubernetes → Cloud sandbox** |

---

## 2. The data, and the one rule we keep

- **Training and validation:** the **HDFS logs from Loghub**, which come with labelled anomalies (labelled per block).
- **Production traffic:** **held-out HDFS logs replayed through the live API.** Because they're labelled, we can measure **model quality live** (precision, recall, F1, false-positive rate), as Project 1 did with real trip counts.
- **Live Kubernetes logs:** shipped from the cluster to prove the **integration** works end to end.

**The rule:** the model is trained on HDFS, so we never claim it detects Kubernetes failures. The Kubernetes stream demonstrates the platform. The HDFS replay demonstrates the model. Keeping the two apart is a training-serving consistency decision, and that's an MLOps responsibility.

**This applies to monitoring too:** every request carries a `source` label (`hdfs_replay` or `k8s_live`). Quality, drift and canary metrics use **only `hdfs_replay`**. The Kubernetes stream gets its own service and integration panels, so it can never distort the model's numbers.

---

## 3. Architecture

```
                         ┌──────────── GitHub ────────────┐
                         │ code · manifests · pinned model │
                         └──┬──────────────────────────┬──┘
              GitHub Actions│(CI: test, scan, build)   │ Argo CD watches
                            ▼                          ▼
                          ECR ───────────────► EKS cluster
                                               ├─ Airflow (Helm, KubernetesExecutor) ── train DAG
                                               ├─ MLflow (Helm)    ── runs + registry
                                               ├─ FastAPI /detect  ── Argo Rollouts canary
                                               ├─ ESO              ── secrets from Secrets Manager
                                               └─ Prometheus · Grafana · Alertmanager · Evidently
                                                        │
              RDS PostgreSQL (MLflow DB, Airflow DB) ◄──┤
              S3 (DVC data, MLflow artifacts)        ◄──┘   all access via Pod Identity
```

**Who builds what:**
- **Terraform** builds the AWS layer (VPC, EKS, RDS, S3, ECR, IAM, Pod Identity, Secrets Manager) and installs **only Argo CD**.
- **Argo CD** installs everything else from Git (app-of-apps), including the AWS Load Balancer Controller that routes canary traffic. Terraform and Argo CD never manage the same thing.

**Training and inference are kept apart:**
- **Two node groups.** Training nodes are tainted, so only training pods land there.
- **Every pod has resource requests and limits,** and inference runs at a higher priority.
- **Airflow's KubernetesExecutor** runs each task in its own pod, sized for that task, on the training nodes.

A heavy training run can't starve the API.

**Who does what in the pipeline:**
- **DVC** versions the data and makes runs reproducible on a laptop.
- **Airflow** orchestrates in the platform.
- Both call the **same Python modules**, so there's one pipeline implementation, not two.

---

## 4. The model lifecycle

```
New DVC data version (or schedule)
  → Airflow: ingest → parse (Drain3) → features → train → evaluate
  → Gate: F1 ≥ threshold AND no worse than champion
  → MLflow: register vN, alias = challenger   (lineage: data version, commit, run, params, image digest)
  → You: scripts/propose_model.sh N  →  edits only api.modelVersion in values-eks.yaml
       (refuses unless vN passed the gates); you commit, push and open the PR
  → You merge the PR (the reviewable human gate)
  → Argo CD syncs → the api Rollout starts a canary
       split by replica count (kind, and EKS by default);
       optional on EKS (stage 16): ALB weights (AWS Load Balancer Controller)
       25% → analysis → 50% → analysis → 100%   (about 8.5 minutes on kind)
       analysis, canary pods vs limits and vs stable (Prometheus):
         5xx rate < 1%, p95 /detect latency < 250 ms (≤ 50 groups: the SLO),
         anomaly rate within ⅓–3× the stable's, unknown-line rate not above the stable's
       pass         → full promotion; the reconcile CronJob then sets champion = vN
       fail         → automatic abort, traffic back on stable; champion unchanged
       inconclusive → too little traffic to judge: the rollout pauses (never passes by default)
  → Rollback = git revert of the pin: another canary; champion follows once it completes
```

**Promotion and the registry stay consistent:** the `champion` alias moves only *after* production has changed. A reconcile CronJob (every 2 minutes, in the monitor's image) asks the stable and canary Services which version they serve; only when both serve the same version (the rollout is complete) does it point `champion` there, recording the previous champion as a tag. During a canary, or after an abort, it changes nothing. On the local Compose stack, `scripts/promote.py` sets the alias by hand (there's no canary there).

**The API retries its model:** a pod that can't load its assigned version (not registered yet, registry down) keeps retrying with backoff, not ready meanwhile. A version whose run didn't pass the gates is refused, so a canary pinned to one never gets ready and Argo Rollouts aborts it at the progress deadline (10 minutes).

**What's pinned, and how:**
- **The model version** is pinned in Git. Normally every replica serves it. During a canary, the stable and canary replicas each serve **their own assigned version**. Every prediction returns and records the version that made it.
- **The application image** is pinned by **immutable digest** in the manifests. Pushing to ECR deploys nothing by itself: CI updates the digest in Git, and Argo CD deploys it from there.

**Readiness:** a pod reports ready only once its assigned model version has downloaded, loaded and matches its assignment (a startup probe, then a readiness probe). Until then it gets no traffic.

- **The model ships with its preprocessing** (the parser and feature code), so training and serving can't drift apart.
- **A new model needs no new application image:** model CD is separate from app CD.

---

## 5. CI, CD, CT and monitoring

| Process | Trigger | Tools |
|---|---|---|
| Infrastructure CI | pull request | GitHub Actions, Terraform fmt / validate / plan |
| Infrastructure CD | manual approval | Terraform (GitHub environment approval) |
| Application CI | pull request | GitHub Actions, pytest, Trivy |
| Application CD | merge to main | ECR, Argo CD |
| Model CD | model promotion | MLflow → pin PR → Argo CD → Argo Rollouts |
| Continuous training | new DVC data version (or schedule) | Airflow: compares data hashes, so it runs once per version |
| Continuous monitoring | always | Prometheus, Grafana, Evidently, Alertmanager |

**What's monitored:**
- **Service:** latency, errors and throughput, against **SLOs**, with HPA scaling.
- **Data quality:** parse failures, missing features, and the **unknown-template rate** (the best drift signal for logs).
- **Drift:** Evidently, comparing live features with the training baseline.
- **Model quality:** precision, recall, F1 and false-positive rate on the replayed, labelled HDFS traffic.
- **Everything broken down by model version.**

---

## 6. Where it runs

| Stage | Where | Why |
|---|---|---|
| Core pipeline | **laptop, Docker Compose** (Postgres, SeaweedFS, MLflow, Airflow) | fast iteration, no clock |
| Platform rehearsal | **laptop, kind or k3d** | get Helm, Argo CD and the manifests right before the sandbox |
| Production-style | **Cloud sandbox: EKS, RDS, S3, ECR** | the real platform |

*The local S3-compatible store is SeaweedFS, not MinIO: MinIO stopped publishing community images in October 2025 and was archived in April 2026.*

**The sandbox wipe (decided):** every session is **rebuild, not restore**.
- Terraform brings up the AWS layer, and Argo CD brings up the platform.
- The Airflow DAG retrains from the DVC data (kept safe on the laptop's SeaweedFS, and pushed to S3 at bring-up).
- The gate registers the model, and you promote it.
- That proves the pipeline at bring-up, but **CT is demonstrated separately:** a held-back slice of HDFS is published later as a new DVC version, and the DAG retrains by itself (like Project 1's `release_month.py`).
- Goal: **one documented start-up sequence**, timed, as in Project 1.

**Sandbox constraints (verified in stage 0, 7 Dec 2026, against Pluralsight's published list):**

| Limit | Design response |
|---|---|
| EC2: t2/t3/t3a/t4g, micro to medium only; **max 9 instances** | all nodes **t3.medium** (2 vCPU / 4 GB), On-Demand |
| Spot: not supported | On-Demand node groups only |
| PrivateLink: not supported | no interface VPC endpoints; public EKS API endpoint |
| Route 53 domains: not supported | no custom domain or HTTPS certificate; UIs through the ALB address or port-forwarding |
| RDS: t3/t4g micro to medium, ≤ 50 GB | db.t3.micro or small, 20 GB |
| EKS: standard-support versions only | pin a current standard version |
| Not listed (to confirm with Support) | NAT gateway (fallback: nodes in public subnets with tight security groups); EBS CSI volumes |

Proven live: EKS + managed node group + Pod Identity add-on + RDS (backups, password in Secrets Manager) came up together in **10 minutes**.

**Memory budget (9 × t3.medium, about 3.3 GB usable each):** Airflow ≈ 3 GB, Argo CD + Rollouts ≈ 1.5 GB, Prometheus/Grafana/Alertmanager ≈ 2 GB, MLflow + ESO + ALB controller ≈ 1 GB, FastAPI ≈ 1.5 GB, training ≈ 2 GB. That's about **11 GB, or 5–6 nodes**, leaving 3 spare. It holds only if every pod has requests and limits, Airflow and Argo CD run lean, and **VPC CNI prefix delegation** is on (otherwise a t3.medium can run only about 17 pods).

**Backups are separate from rebuilds:** RDS automated backups and S3 versioning are turned on. Because the sandbox deletes the backups too, recovery is **tested within a session**: restore an RDS snapshot to a new instance, and restore an older S3 object version. The steps are documented as a recovery runbook, separate from the start-up sequence.

---

## 7. Implementation stages

| # | Stage | Done when |
|---|---|---|
| 0 | **Sandbox capability check** ✓ done 7 Dec 2026 (see the constraints in section 6); repo, Python env, pre-commit, CI skeleton | findings recorded in `docs/results/`; the first PR passes CI |
| 1 | HDFS data + DVC (SeaweedFS remote); train / held-out / CT-slice split | `dvc pull` on a clean clone gives identical data |
| 2 | Parser (Drain3) + features, as a package shared by training and serving | unit tests pass; the same code is used in both |
| 3 | Training + evaluation + MLflow tracking | tracked runs with precision / recall / F1 / FPR |
| 4 | Gate + registry (aliases) + lineage tags | a weak model is rejected; a good one is a challenger with full lineage |
| 5 | Airflow DAG (LocalExecutor locally; concurrency limit, retries, idempotent per data hash, versioned outputs) | end-to-end run in Docker Compose; a duplicate trigger does nothing |
| 6 | FastAPI `/detect`, `/health`, `/metrics`; assigned-version loading; readiness only when loaded; version and `source` on every response | image builds; API tests pass, including the readiness test |
| 7 | Monitoring locally: Prometheus, Grafana, Evidently, data-quality checks, split by `source` | dashboards move under replay traffic; the Kubernetes stream stays out of the quality panels |
| 8 | Local Kubernetes rehearsal: Argo CD app-of-apps, Helm for MLflow and Airflow (KubernetesExecutor) | the whole platform syncs from Git on kind/k3d |
| 9 | Terraform AWS layer (two t3.medium On-Demand node groups, prefix delegation, RDS with backups, versioned S3) + Argo CD bootstrap | EKS, RDS, S3 and ECR come up; Argo CD syncs the platform |
| 10 | Security: Pod Identity, Secrets Manager + ESO, separate DB users per app | no static AWS keys or plain-text passwords anywhere |
| 11 | App CD: CI pushes the image, then commits its digest; Argo CD deploys | a merge ships by digest, never by a moving tag |
| 12 | Model CD: `promote.py` → pin PR → Rollouts canary (replica-count split + Prometheus analysis) → champion alias after success; abort; rollback; reconcile job | a good model rolls out; a bad one aborts with the registry unchanged; rollback restores both |
| 13 | Live traffic: HDFS replay (quality) + Kubernetes log shipping (integration) | live quality metrics per version; cluster logs flowing on their own panels |
| 14 | CT demo: publish the held-back slice as a new DVC version | the DAG retrains by itself; a new challenger is registered with that data version in its lineage |
| 15 | Reliability: SLOs, load test, HPA, failure tests (pods, MLflow, the DB connection, a training spike against inference), backup restore | documented results for each scenario |
| 16 | Optional: the canary's weights on an ALB on EKS (Terraform `enable_alb`: AWS Load Balancer Controller, its IAM role, the API's Ingress) | one good-model canary through the ALB (25 → 50 → 100, analysis passes, champion moved); `eks_down.sh` deletes the ALB first |
| 17 | README + docs + dated evidence, in Project 1's style | a hiring manager gets it in two minutes |

---

## 8. Technology stack

| Area | Tools |
|---|---|
| Infrastructure | Terraform · EKS · RDS PostgreSQL · S3 · ECR |
| Security | IAM · GitHub OIDC · EKS Pod Identity · Secrets Manager · External Secrets Operator |
| Data | DVC · SeaweedFS (local) / S3 · Drain3 · pandas |
| Orchestration | Airflow (Helm) |
| Tracking and registry | MLflow (Helm) · PostgreSQL · S3 |
| Serving | FastAPI · Docker · Kubernetes · HPA |
| CI/CD | GitHub Actions · Trivy · Argo CD · Argo Rollouts · AWS Load Balancer Controller (canary weights) |
| Monitoring | Prometheus · Grafana · Alertmanager · Evidently |
| Local | Docker Compose · kind / k3d |

**No new major tools beyond this list.** **Deliberately left out:** LSTM, advanced tuning, Kubeflow, KServe (Project 4), GPUs, a feature store, Kafka.

---

## 9. Carried over from Project 1

- **The roles:** Claude Code builds on branches and never creates AWS resources. You merge on GitHub and run Terraform.
- **Secrets** only in gitignored files, Secrets Manager or ESO. Never in the repo.
- **Pluralsight's published list decides.** Use only services and instance types it lists. Never test whether something is allowed by attempting it, even as a dry run: that counts as misuse and suspends the lab (lesson from 7 Dec 2026).
- **The Git order:** push → merge PR → pull → apply.
- **Prove each stage live** and keep dated evidence.
- **The README:** short and plain, with the detail in docs/.

---

## 10. What makes this project valuable for MLOps

- operating a self-hosted ML platform;
- reproducible, orchestrated training pipelines;
- model governance and lineage;
- GitOps-based model promotion;
- progressive model delivery and automated rollback;
- continuous training and monitoring;
- production reliability and security.

These are the engineering responsibilities we want to demonstrate, not sophisticated ML algorithms.

---

## 11. Done when

From one start-up sequence, the platform comes up on EKS, retrains itself, and waits for a person to promote the model. A promotion becomes a reviewed PR, the model rolls out as a canary (or aborts by itself), and Grafana shows service SLOs, drift, data quality and live model quality per version. A hiring manager sees all of this in two minutes, and you can explain every part without notes.
