variable "name" {
  description = "The cluster's name."
  type        = string
}

variable "kubernetes_version" {
  description = "A Kubernetes version in EKS standard support (pinned)."
  type        = string
}

variable "subnet_ids" {
  description = "The public subnets: the control plane's network interfaces and the nodes."
  type        = list(string)
}

variable "public_access_cidrs" {
  description = "Who may reach the public API endpoint (CIDRs)."
  type        = list(string)
}

variable "admin_principal_arns" {
  description = "IAM principals given cluster admin (access entries): the identity that applies, and any listed."
  type        = set(string)
}

variable "cluster_role_arn" {
  type = string
}

variable "node_role_arn" {
  type = string
}

variable "pod_identities" {
  description = "EKS Pod Identity: service account (namespace/name) => the IAM role it gets."
  type        = map(string)
}

variable "node_groups" {
  description = "Managed node groups: size, instance type, labels and taints."
  type = map(object({
    size          = number
    instance_type = string
    labels        = map(string)
    taints = optional(list(object({
      key    = string
      value  = string
      effect = string
    })), [])
  }))
}

variable "max_pods" {
  description = "The kubelet's maxPods (nodeadm). EKS reserves 255 Mi + 11 Mi per pod, so it sets the allocatable memory."
  type        = number
  default     = 30
}

variable "root_volume_gb" {
  type    = number
  default = 30
}

variable "addon_versions" {
  description = "Add-on versions, pinned. An empty string uses EKS's default version for the cluster's Kubernetes version (and a null entry skips the add-on)."
  type        = map(string)
}

variable "instance_tags" {
  description = "Tags for the nodes' instances and volumes (default_tags don't reach them)."
  type        = map(string)
  default     = {}
}
