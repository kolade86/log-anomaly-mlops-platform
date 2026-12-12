variable "name" {
  type = string
}

variable "vpc_id" {
  type = string
}

variable "subnet_ids" {
  description = "The private subnets (no route out)."
  type        = list(string)
}

variable "client_security_group_id" {
  description = "The only security group allowed in on 5432 (the nodes')."
  type        = string
}

variable "engine_version" {
  description = "PostgreSQL major version (RDS picks its newest minor at creation)."
  type        = string
}

variable "instance_class" {
  type = string
}

variable "allocated_storage_gb" {
  type = number
}
