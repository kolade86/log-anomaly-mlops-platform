variable "name" {
  description = "Name prefix for the network's resources."
  type        = string
}

variable "cidr" {
  description = "The VPC's CIDR block."
  type        = string
  default     = "10.40.0.0/16"
}

variable "az_ids" {
  description = "Two availability-zone IDs (not names: names differ per account) that EKS supports."
  type        = list(string)

  validation {
    condition     = length(var.az_ids) == 2
    error_message = "Give exactly two availability-zone IDs."
  }
  validation {
    # EKS doesn't place control planes in use1-az3 (us-east-1e)
    condition     = !contains(var.az_ids, "use1-az3")
    error_message = "use1-az3 isn't supported by EKS."
  }
}

variable "cluster_name" {
  description = "The EKS cluster's name, for the subnet discovery tags."
  type        = string
}
