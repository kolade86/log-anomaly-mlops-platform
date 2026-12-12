variable "chart_version" {
  description = "The argo-cd chart, pinned (the same as scripts/kind_up.sh)."
  type        = string
}

variable "values_file" {
  description = "Argo CD's values (deploy/argocd/values.yaml, shared with kind)."
  type        = string
}

variable "root_chart" {
  description = "The root Application's chart (deploy/argocd/root)."
  type        = string
}

variable "repo_url" {
  description = "The Git repository Argo CD syncs from."
  type        = string
}

variable "target_revision" {
  description = "The branch, tag or commit to sync."
  type        = string
}

variable "facts" {
  description = "The environment's facts, passed to the root Application and from it to the apps."
  type        = any
}
