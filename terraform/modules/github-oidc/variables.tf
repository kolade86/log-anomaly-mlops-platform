variable "name" {
  description = "Role name prefix (the AWS layer's roles start with it too)."
  type        = string
}

variable "region" {
  description = "The region of the ECR repositories and secrets the roles may use."
  type        = string
}

variable "github" {
  description = "The repository whose workflows may assume the roles, with the numeric IDs of its owner and itself (the sandbox root validates them)."
  type = object({
    owner      = string
    owner_id   = string
    repository = string
    repo_id    = string
  })
}
