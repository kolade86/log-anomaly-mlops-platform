# Stage 0: sandbox capability probe (7 Dec 2026)

Before building anything, we checked what the Pluralsight Cloud sandbox lets
Project 2 use. The two probe logs are in this folder:

| Log | Run |
|---|---|
| [`probe-20261207-171213.txt`](probe-20261207-171213.txt) | quick probe |
| [`probe-20261207-171708.txt`](probe-20261207-171708.txt) | full probe (quick checks, then a real EKS cluster and RDS instance) |

The account ID, VPC ID and subnet IDs in the logs are replaced with `<account-id>`, `<vpc-id>` and `<subnet-id>`. Nothing else in the logs was changed.

The probe script isn't kept in the repo; it was a one-off check. These logs and this summary are the record.

## What we found

**Quick probe: 20 checks passed.** These all work:

- S3, with versioning
- ECR
- Secrets Manager
- IAM roles with a Pod Identity trust
- the GitHub OIDC provider
- the EKS Pod Identity add-on
- RDS PostgreSQL on db.t3.micro, db.t4g.micro and db.t3.small
- ELBv2 reads (needed by the AWS Load Balancer Controller)

The On-Demand vCPU quota is 32.

**Instance-type dry runs.** An organization service control policy denied
t3.large, t3.xlarge, t3a.large, m5.xlarge, c5.large, r5.large and r6i.large.
AWS policy did not deny m5.large, m5a.large, m6i.large or m7i.large. (The logs
here record only t3.medium, t3.large, t3.xlarge, m5.large and m5.xlarge.)

**Full probe.** These all came up ACTIVE together, and the create phase took
10 minutes:

- an EKS cluster
- a managed node group of 2 × m6i.large
- the Pod Identity add-on
- RDS PostgreSQL, with backups on and the password managed by Secrets Manager

## The lab was suspended

Pluralsight then suspended that lab for "invalid EC2 instance type".

Pluralsight's published list allows only t2, t3, t3a and t4g instances, in
micro to medium sizes, and at most 9 of them. Its monitoring flags anything
else. That included the m6i.large nodes and the dry runs. **AWS policy passing
a type does not mean Pluralsight allows it.**

Cleanup was interrupted, which is why the full-probe log stops at "waiting for
node group deletion". Pluralsight reclaims suspended accounts. A new sandbox
worked normally.

## Decisions

- Nodes are **t3.medium, On-Demand, at most 9 instances**, with **VPC CNI
  prefix delegation** on.
- NAT gateway and EBS CSI volumes aren't on Pluralsight's list. Confirm them
  with Support before stage 9.
