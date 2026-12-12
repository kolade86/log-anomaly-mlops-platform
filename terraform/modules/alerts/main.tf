# Where Alertmanager sends alerts outside the cluster: an SNS topic, and an email
# subscription to it when alert_email is set (AWS mails a confirmation link first; until
# it's clicked the subscription stays "pending confirmation" and nothing is delivered).
# Alertmanager publishes with sigv4, as its pod's role (EKS Pod Identity): the root grants
# sns:Publish on this topic to that role.

resource "aws_sns_topic" "alerts" {
  name = var.name
}

resource "aws_sns_topic_subscription" "email" {
  count     = nonsensitive(var.email != "") ? 1 : 0 # only whether it is set
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.email
}
