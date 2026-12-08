# Log Anomaly Detection on an Open-Source MLOps Platform

A production-style, open-source MLOps platform on Kubernetes (EKS), with log
anomaly detection as its workload: Loghub HDFS logs, parsed with Drain3 and
scored with an Isolation Forest. The model is deliberately simple. The work is
in the platform around it: versioned data, an orchestrated and gated training
pipeline, a model registry with human promotion, GitOps canary releases,
rollback, and monitoring against SLOs.

## Status

| # | Stage | Status |
|---|---|---|
| 0 | Sandbox capability check; repo, Python env, pre-commit, CI skeleton | in progress |
| 1 | HDFS data + DVC; train / held-out / CT-slice split | planned |
| 2 | Parser (Drain3) + features, shared by training and serving | planned |
| 3 | Training + evaluation + MLflow tracking | planned |
| 4 | Gate + registry (aliases) + lineage tags | planned |
| 5 | Airflow DAG | planned |
| 6 | FastAPI `/detect`, `/health`, `/metrics` | planned |
| 7 | Monitoring locally: Prometheus, Grafana, Evidently | planned |
| 8 | Local Kubernetes rehearsal: Argo CD, Helm for MLflow and Airflow | planned |
| 9 | Terraform AWS layer + Argo CD bootstrap | planned |
| 10 | Security: Pod Identity, Secrets Manager + ESO | planned |
| 11 | App CD: image deployed by digest | planned |
| 12 | Model CD: promotion PR, Argo Rollouts canary, rollback | planned |
| 13 | Live traffic: HDFS replay + Kubernetes log shipping | planned |
| 14 | Continuous training demo | planned |
| 15 | Reliability: SLOs, load test, HPA, failure tests, backup restore | planned |
| 16 | README, docs and dated evidence | planned |

## Planned stack

Terraform · EKS · RDS PostgreSQL · S3 · ECR · DVC · Drain3 · Airflow · MLflow ·
FastAPI · GitHub Actions · Argo CD · Argo Rollouts · External Secrets Operator ·
Prometheus · Grafana · Alertmanager · Evidently

## Docs

- [Design](docs/design.md)
- [Results and evidence](docs/results/)
