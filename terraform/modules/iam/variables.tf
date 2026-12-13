variable "name" {
  description = "Role name prefix."
  type        = string
}

variable "app_role_mode" {
  description = "shared: one role for every app pod. per_app: one role per app, each scoped to what it needs (production)."
  type        = string
}

variable "buckets" {
  description = "Bucket ARNs by key (dvc, mlflow, capture, airflow-logs)."
  type        = map(string)
}

variable "secrets_arn_prefix" {
  description = "ESO may read the secrets whose ARN starts with this (arn:...:secret:log-anomaly/)."
  type        = string
}

variable "lb_controller" {
  description = "Create the AWS Load Balancer Controller's role (the API's ALB, stage 16)."
  type        = bool
  default     = false
}
