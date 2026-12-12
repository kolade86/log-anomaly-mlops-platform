variable "name" {
  description = "Bucket name prefix: <name>-<account-id>-<bucket>."
  type        = string
}

variable "buckets" {
  description = "Bucket keys, and how many days objects live (0: forever)."
  type        = map(number)
  default = {
    dvc            = 0
    mlflow         = 0
    capture        = 7  # prediction capture: the monitor reads the last 15 minutes
    "airflow-logs" = 14 # task logs
  }
}
