variable "name" {
  description = "The topic's name."
  type        = string
}

variable "email" {
  description = "Where alerts are mailed. Empty: no subscription (the topic still exists)."
  type        = string
  sensitive   = true
}
