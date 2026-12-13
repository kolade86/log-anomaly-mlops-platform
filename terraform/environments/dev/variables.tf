# The Pluralsight Cloud sandbox allows only part of AWS (its published list, read
# 12 Dec 2026). The validations below refuse what it doesn't allow, before anything is
# created: the sandbox suspends a lab that tries.

variable "region" {
  description = "AWS region: the sandbox allows us-east-1 and us-west-2 only."
  type        = string
  default     = "us-east-1"
  validation {
    condition     = contains(["us-east-1", "us-west-2"], var.region)
    error_message = "The sandbox allows us-east-1 and us-west-2 only."
  }
}

variable "github" {
  description = <<-EOT
    The repository whose workflows may assume the GitHub roles, with the numeric IDs of
    its owner and itself (GitHub's ID-qualified OIDC subject:
    repo:<owner>@<owner-id>/<repo>@<repo-id>:environment:<environment>). The IDs:
    https://api.github.com/repos/<owner>/<repo> (owner.id and id).
  EOT
  type = object({
    owner      = string
    owner_id   = string
    repository = string
    repo_id    = string
  })
  validation {
    condition     = can(regex("^[0-9]+$", var.github.owner_id)) && can(regex("^[0-9]+$", var.github.repo_id))
    error_message = "owner_id and repo_id are GitHub's numeric IDs."
  }
}

variable "eks_public_access_cidrs" {
  description = "Who may reach the EKS API's public endpoint. Open by default: GitHub-hosted runners (the terraform-plan workflow) have no fixed addresses. Production: a private endpoint reached from self-hosted runners or a VPN (docs/sandbox-tradeoffs.md)."
  type        = list(string)
  default     = ["0.0.0.0/0"]
  validation {
    condition     = length(var.eks_public_access_cidrs) > 0 && alltrue([for c in var.eks_public_access_cidrs : can(cidrhost(c, 0))])
    error_message = "Give one or more CIDRs."
  }
}

variable "enable_alb" {
  description = "Stage 16 (optional): the AWS Load Balancer Controller, its IAM role (7 roles shared, 10 per_app) and an ALB for the API's canary weights. Off (the default): the canary splits by replica count, as on kind (6 roles). Built and tested offline, not yet run on EKS."
  type        = bool
  default     = false
}

variable "admin_cidrs" {
  description = "With enable_alb: who may reach the API's ALB (HTTP, internet-facing): your own addresses, e.g. [\"<your-ip>/32\"]. Never open to everyone. Personal: put it only in terraform.tfvars (gitignored)."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for c in var.admin_cidrs : can(cidrhost(c, 0)) && !contains(["0.0.0.0/0", "::/0"], c)])
    error_message = "admin_cidrs: valid CIDRs, and not 0.0.0.0/0 or ::/0 (the ALB is open only to them)."
  }
  validation {
    condition     = !(var.install_argocd && var.enable_alb) || length(var.admin_cidrs) > 0
    error_message = "admin_cidrs is required with enable_alb (the API's ALB accepts only these sources)."
  }
}

variable "eks_admin_principal_arns" {
  description = "IAM principals made cluster admin. Empty (the default): the identity running the apply (from the credentials: an assumed-role session counts as its role). Set it only to name other or extra admins, as role or user ARNs; then include yourself. github-terraform is added automatically."
  type        = list(string)
  default     = []
  validation {
    condition     = alltrue([for a in var.eks_admin_principal_arns : can(regex("^arn:aws:iam::[0-9]{12}:(role|user)/", a))])
    error_message = "IAM role or user ARNs only (arn:aws:iam::<account-id>:role/<name>), not an sts session ARN."
  }
}

variable "app_role_mode" {
  description = "IAM for the app pods: per_app (one role per app, each scoped to what it needs: the production standard) or shared (one role for all four, when the sandbox's 10-role limit is tight). scripts/eks_up.sh recommends one."
  type        = string
  default     = "shared"
  validation {
    condition     = contains(["shared", "per_app"], var.app_role_mode)
    error_message = "app_role_mode: shared or per_app."
  }
}

# --- nodes ----------------------------------------------------------------------------

variable "node_instance_type" {
  description = "EC2 type for both node groups (t3.medium: 2 vCPU, 4 GiB)."
  type        = string
  default     = "t3.medium"
  validation {
    # the sandbox: t2/t3/t3a/t4g micro to medium, m4/m5 medium and large. t4g is
    # refused here too: it's ARM, and our images are built for amd64.
    condition     = can(regex("^((t2|t3|t3a)\\.(micro|small|medium)|(m4|m5)\\.(medium|large))$", var.node_instance_type))
    error_message = "Allowed: t2/t3/t3a micro, small or medium, or m4/m5 medium or large (t4g is ARM: our images are amd64)."
  }
}

variable "platform_node_count" {
  description = "Nodes in the platform group."
  type        = number
  default     = 4
  validation {
    condition     = var.platform_node_count >= 1 && var.platform_node_count + var.training_node_count <= 9
    error_message = "The sandbox allows at most 9 instances in all (stopped ones included)."
  }
}

variable "training_node_count" {
  description = "Nodes in the training group (tainted pool=training)."
  type        = number
  default     = 1
  validation {
    condition     = var.training_node_count >= 1 && var.training_node_count <= 8
    error_message = "1 to 8 training nodes (the total is checked on platform_node_count)."
  }
}

variable "max_pods" {
  description = "The kubelet's maxPods. EKS reserves 255 Mi + 11 Mi per pod: 30 leaves ~3.09 GiB allocatable on a t3.medium."
  type        = number
  default     = 30
  validation {
    condition     = var.max_pods >= 17 && var.max_pods <= 110
    error_message = "maxPods: 17 to 110."
  }
}

variable "node_volume_gb" {
  description = "Each node's gp3 root volume."
  type        = number
  default     = 30
  validation {
    condition     = var.node_volume_gb >= 20 && var.node_volume_gb <= 100
    error_message = "The sandbox allows volumes of at most 100 GB."
  }
}

# --- EKS ------------------------------------------------------------------------------

variable "kubernetes_version" {
  description = "EKS Kubernetes version, in standard support (1.37: until 1 Dec 2027)."
  type        = string
  default     = "1.37"
  validation {
    condition     = can(regex("^1\\.[0-9]+$", var.kubernetes_version))
    error_message = "A Kubernetes minor version, e.g. 1.37."
  }
}

variable "addon_versions" {
  description = "Managed add-on versions, pinned. \"\": EKS's default for the Kubernetes version (resolved at plan; pin it after the first apply). null: not installed."
  type        = map(string)
  default = {
    vpc-cni                = "v1.23.2-eksbuild.12"
    kube-proxy             = "v1.37.0-eksbuild.39"
    coredns                = "v1.14.7-eksbuild.35"
    eks-pod-identity-agent = ""
    metrics-server         = ""
  }
}

# --- RDS ------------------------------------------------------------------------------

variable "rds_engine_version" {
  description = "PostgreSQL major version (RDS picks the newest minor)."
  type        = string
  default     = "18"
}

variable "rds_instance_class" {
  type    = string
  default = "db.t3.micro"
  validation {
    condition     = can(regex("^db\\.(t3|t4g)\\.(micro|small|medium)$", var.rds_instance_class))
    error_message = "The sandbox allows db.t3 or db.t4g, micro to medium."
  }
}

variable "rds_storage_gb" {
  type    = number
  default = 20
  validation {
    condition     = var.rds_storage_gb >= 20 && var.rds_storage_gb <= 50
    error_message = "RDS storage: 20 to 50 GB (the sandbox allows at most 50)."
  }
}

# --- alerts ---------------------------------------------------------------------------

variable "alert_email" {
  description = "Where Alertmanager's alerts are mailed (SNS email subscription; AWS sends a confirmation link first). Empty: no subscription. Personal: set it only in your gitignored terraform.tfvars."
  type        = string
  default     = ""
  sensitive   = true
  validation {
    condition     = var.alert_email == "" || can(regex("^[^@\\s]+@[^@\\s]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email: an email address, or empty for no subscription."
  }
}

# --- the cluster layer (install_argocd = true) ---------------------------------------

variable "install_argocd" {
  description = "Install the cluster layer: Argo CD, ESO, platform-base, kube-prometheus-stack, Argo Rollouts and the Applications (module cluster; versions in deploy/addons.yaml). false for the first apply (the AWS layer: the cluster must exist before the helm provider can reach it, and the images aren't in ECR yet); true for the second, once the images workflow has pushed them."
  type        = bool
  default     = false
}

variable "repo_url" {
  description = "This repository's HTTPS clone URL (Argo CD syncs from it)."
  type        = string
  default     = ""
  validation {
    condition     = !var.install_argocd || startswith(var.repo_url, "https://")
    error_message = "repo_url (https://...) is required to install the cluster layer."
  }
}

variable "target_revision" {
  description = "The branch, tag or commit Argo CD syncs. The image tags it deploys are in Git (values-eks.yaml), never here."
  type        = string
  default     = "main"
}
