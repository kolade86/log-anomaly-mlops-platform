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
    The repository whose workflows may assume the roles, with the numeric IDs of its
    owner and itself (GitHub's ID-qualified OIDC subject:
    repo:<owner>@<owner-id>/<repo>@<repo-id>:environment:<environment>). The IDs come from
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

variable "name" {
  description = "Role and resource name prefix (the AWS layer's roles start with it too)."
  type        = string
  default     = "log-anomaly"
}
