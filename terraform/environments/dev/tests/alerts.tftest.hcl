# Offline (mocked AWS): the alerts module's SNS topic, and an email subscription only
# when an address is given.

mock_provider "aws" {
  mock_resource "aws_sns_topic" {
    defaults = { arn = "arn:aws:sns:us-east-1:123456789012:log-anomaly-alerts" }
  }
}

variables {
  name  = "log-anomaly-alerts"
  email = ""
}

run "no_email_no_subscription" {
  command = apply # mocked: nothing leaves this machine
  module {
    source = "../../modules/alerts"
  }
  assert {
    condition     = length(aws_sns_topic_subscription.email) == 0
    error_message = "No address: no subscription."
  }
}

run "an_email_subscription_to_the_topic" {
  command = apply
  module {
    source = "../../modules/alerts"
  }
  variables { email = "someone@example.invalid" }
  assert {
    condition     = aws_sns_topic_subscription.email[0].protocol == "email" && aws_sns_topic_subscription.email[0].topic_arn == aws_sns_topic.alerts.arn
    error_message = "An address: one email subscription to the alerts topic."
  }
}
