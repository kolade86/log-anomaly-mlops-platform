# Log Anomaly Detection on an Open-Source MLOps Platform

A log anomaly detector (HDFS logs, Isolation Forest) inside a production-style MLOps
platform, built from open-source tools and run on AWS EKS from code.

The model is deliberately simple. The work is the platform around it
([design](docs/design.md)).

## The two-minute story

- **Reproducible pipeline.** Data is versioned with DVC; Airflow runs the pipeline. A
  retrain gives an identical model ([stage 3](docs/results/2026-12-10-stage3-training/)).
  The same model was rebuilt identically in a second AWS account, from a different
  commit: the same metrics, threshold and data hashes
  ([stage 13](docs/results/2026-12-13-stage13-eks/)). The reproducibility gate refused
  a run trained from uncommitted changes ([stage 9](docs/results/2026-12-12-stage9-eks/)).
- **Quality gates and a registry.** A model is registered in MLflow only if it passes four
  gates: quality, champion, reproducibility, lineage. A person approves each release with
  a one-line pull request
  ([stage 4](docs/results/2026-12-10-stage4-gates-registry/),
  [runbook](docs/runbook-eks.md#release-a-new-model-on-eks-the-checklist)).
- **Model release by canary.** On EKS, v2 was released from a one-line PR: Argo Rollouts
  moved it 25% → 50% → 100%, with a live analysis at each step. Within 2 minutes the
  reconciler set MLflow's `champion` alias to v2
  ([stage 13](docs/results/2026-12-13-stage13-eks/)). On kind, a test forced an abort
  with a 1 ms latency limit, and `git revert` rolled back
  ([stage 12](docs/results/2026-12-13-stage12-kind/)).
- **Continuous training.** New data was published; the scheduled pipeline retrained on its
  own; the quality gate rejected the model for too many false alarms (FPR 1.87% against
  a 1% limit) ([stage 14](docs/results/2026-12-19-stage14-ct/)).
- **Monitoring.** Drift, data quality and live quality per model version. Alerts fire,
  resolve, and arrive by email through SNS
  ([stage 7](docs/results/2026-12-10-stage7-monitoring/),
  [stage 9](docs/results/2026-12-12-stage9-eks/)).
- **Resilience.** Argo CD recreated a deleted Deployment at once. A node drain on EKS gave
  0 non-200 responses ([stage 9](docs/results/2026-12-12-stage9-eks/)).
- **SLOs, autoscaling and a load test.** 7,200 requests, 0 failed, p95 183 ms against a
  250 ms SLO. The API scaled from 2 to 4 pods in under a minute and back after the load.
  The burn-rate alert stayed quiet
  ([stage 15, on kind](docs/results/2026-12-19-stage15-kind/), [SLOs](docs/slo.md)).
- **Supply chain and security.** The images workflow signs all 5 images with Cosign
  (keyless) and attaches their SBOMs in ECR, in green runs
  ([stage 13](docs/results/2026-12-13-stage13-eks/)). No stored secrets: GitHub OIDC,
  EKS Pod Identity, Secrets Manager. Terraform builds the AWS layer
  ([trade-offs](docs/sandbox-tradeoffs.md#delivery),
  [verify an image](docs/runbook-eks.md#verify-an-images-signature-and-sbom),
  [design](docs/design.md)).

## Architecture

```mermaid
flowchart TB
  subgraph aws["AWS, built by Terraform"]
    direction LR
    vpc["VPC"] --- eks["EKS"] --- rds["RDS PostgreSQL"] --- s3["S3"] --- ecr["ECR"] --- sm["Secrets Manager"]
  end
  subgraph addons["Cluster add-ons"]
    direction LR
    argocd["Argo CD"] --- rollouts["Argo Rollouts"] --- eso["External Secrets"] --- prom["Prometheus, Grafana, Alertmanager"]
  end
  subgraph apps["Workloads, deployed by Argo CD from Git"]
    direction LR
    airflow["Airflow"] --- mlflow["MLflow"] --- api["API"] --- monitor["Monitor"]
  end
  aws --> addons --> apps
```

```mermaid
flowchart LR
  data["Data (DVC)"] --> pipe["Pipeline (Airflow)"] --> gates{"Gates"}
  gates -- pass --> reg["Registry (MLflow, challenger)"] --> pr["One-line PR"]
  pr --> canary["Canary (Argo Rollouts)"] --> api["API"] --> mon["Monitoring"] --> alerts["Alerts by email"]
  gates -- fail --> stop["Not registered"]
```

## The ML, briefly

- **Data:** Loghub HDFS, split by time into train, held-out and a slice for continuous
  training ([stage 1](docs/results/2026-12-10-stage1-data/)).
- **Parser:** Drain3 learns 44 log templates from train only; then they are frozen
  ([stage 2](docs/results/2026-12-10-stage2-parser-features/)).
- **Features:** template counts per block
  ([stage 2](docs/results/2026-12-10-stage2-parser-features/)).
- **Model:** Isolation Forest. Simple on purpose: the project is about the platform.
- **Threshold:** chosen without labels, at a fixed alert rate on validation.
- **Held-out results** (143,765 blocks): F1 0.536, precision 0.933, recall 0.376, FPR
  0.09%, ROC-AUC 0.979. The ranking is good; the label-free threshold trades recall for
  very few false alarms ([stage 3](docs/results/2026-12-10-stage3-training/)).

## How a model gets to production

The full checklist is in the
[runbook](docs/runbook-eks.md#release-a-new-model-on-eks-the-checklist).

1. **Train:** the Airflow DAG runs the DVC pipeline.
2. **Gates:** quality, champion, reproducibility and lineage.
3. **Challenger:** a passing model is registered with the `challenger` alias.
4. **PR:** `scripts/propose_model.sh N` pins the version; a person reviews and merges.
5. **Canary:** Argo Rollouts shifts traffic 25% → 50% → 100%, with an analysis at each step.
6. **Champion:** after full promotion, the reconciler moves `champion` to the new version.

## Tech stack

Terraform · EKS · RDS PostgreSQL · S3 · ECR · DVC · Drain3 · scikit-learn · Airflow ·
MLflow · FastAPI · GitHub Actions · Argo CD · Argo Rollouts · External Secrets Operator ·
Prometheus · Grafana · Alertmanager · Evidently · Cosign · Syft · ORAS · kind

## Known limitations and next steps

**ML**
- When new data joined training, validation came from the new period. The threshold
  dropped and the model was rejected. Where validation should come from is an open ML
  change ([stage 14](docs/results/2026-12-19-stage14-ct/)).
- The validation alert rate is 1.85% against a 3% target, because tied scores are never
  split ([stage 3](docs/results/2026-12-10-stage3-training/)).

**Platform**
- The monitor's window cap limits the calculation, not what it loads, so its memory still
  grows with traffic ([stage 15](docs/results/2026-12-19-stage15-kind/)).
- At the tested load the API needed all 4 pods: no autoscaling headroom
  ([stage 15](docs/results/2026-12-19-stage15-kind/)).

**Production next steps** ([sandbox trade-offs](docs/sandbox-tradeoffs.md))
- A load balancer with weighted canary traffic.
- A tested database restore.
- Signature verification in the cluster.
- SSO for Airflow.

## Run it

- Locally (Docker Compose, kind): [docs/local-runbook.md](docs/local-runbook.md).
- On EKS: [docs/runbook-eks.md](docs/runbook-eks.md).

## Evidence index

| Stage | What it proves | Evidence |
|---|---|---|
| 1 | Data versioned with DVC, split by time | [2026-12-10-stage1-data](docs/results/2026-12-10-stage1-data/) |
| 2 | Frozen parser and features | [2026-12-10-stage2-parser-features](docs/results/2026-12-10-stage2-parser-features/) |
| 3 | Training, held-out metrics, deterministic retrain | [2026-12-10-stage3-training](docs/results/2026-12-10-stage3-training/) |
| 4 | Gates, registry, lineage, no pickle | [2026-12-10-stage4-gates-registry](docs/results/2026-12-10-stage4-gates-registry/) |
| 5 | Airflow: idempotent runs, retries; run-or-skip | [2026-12-10-stage5-airflow](docs/results/2026-12-10-stage5-airflow/), [2026-12-10-pipeline-run-or-skip](docs/results/2026-12-10-pipeline-run-or-skip/) |
| 6 | The inference API | [2026-12-10-stage6-api](docs/results/2026-12-10-stage6-api/) |
| 7 | Monitoring and alerts | [2026-12-10-stage7-monitoring](docs/results/2026-12-10-stage7-monitoring/) |
| 8 | GitOps on kind, self-heal | [2026-12-11-stage8-kind-gitops](docs/results/2026-12-11-stage8-kind-gitops/) |
| 9 | The platform on EKS: pipeline, self-heal, node drain, alerts by email | [2026-12-12-stage9-eks](docs/results/2026-12-12-stage9-eks/) |
| 12 | Canary release, abort, rollback | [2026-12-13-stage12-kind](docs/results/2026-12-13-stage12-kind/) |
| 13 | v2 released by canary on EKS; v1 identical in a second account; SBOM in ECR | [2026-12-13-stage13-eks](docs/results/2026-12-13-stage13-eks/) |
| 14 | Continuous training and the gate rejecting a model | [2026-12-19-stage14-ct](docs/results/2026-12-19-stage14-ct/) |
| 15 | SLOs, autoscaling, load test | [2026-12-19-stage15-kind](docs/results/2026-12-19-stage15-kind/) |

## Dataset credit

HDFS_v1 from [Loghub](https://github.com/logpai/loghub): Jieming Zhu, Shilin He,
Pinjia He, Jinyang Liu, Michael R. Lyu, *Loghub: A Large Collection of System
Log Datasets for AI-driven Log Analytics*, ISSRE 2023. Downloaded from
[Zenodo record 8196385](https://zenodo.org/records/8196385) (CC BY 4.0).
