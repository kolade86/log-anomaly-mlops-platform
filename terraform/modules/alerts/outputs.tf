output "topic_arn" {
  value = aws_sns_topic.alerts.arn
}

output "email_subscribed" {
  description = "Whether an email subscription exists (it needs confirming by mail)."
  value       = length(aws_sns_topic_subscription.email) > 0
}

output "topic_name" {
  value = aws_sns_topic.alerts.name
}
