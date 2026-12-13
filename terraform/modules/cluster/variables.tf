variable "deploy_dir" {
  description = "This repository's deploy/ folder: addons.yaml, the add-ons' values, platform-base and the Applications' chart."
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

variable "platform_values" {
  description = "platform-base's values from Terraform: the RDS host name and the ClusterSecretStore's settings."
  type        = any
}

variable "facts" {
  description = "What the Applications get from Terraform: only what Git can't know (registry, buckets, region, secret names). Never the image tag: that's in Git."
  type        = any
  validation {
    condition     = !anytrue([for k in keys(var.facts) : can(regex("(?i)tag", k))])
    error_message = "No image tag from Terraform: the tags live in the values files in Git (scripts/set_image_tag.sh)."
  }
}

variable "alerting" {
  description = "Alertmanager's SNS receiver: the topic ARN and its region (kube-prometheus-stack's eks values read .Values.alerting)."
  type = object({
    snsTopicArn = string
    region      = string
  })
}

variable "load_balancer_controller" {
  description = "Stage 16 (optional): the AWS Load Balancer Controller's settings (clusterName, region, vpcId: the pods can't read them from IMDS). null: not installed."
  type = object({
    clusterName = string
    region      = string
    vpcId       = string
  })
  default = null
}
