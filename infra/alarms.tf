# ---------------------------------------------------------------
# Alarms: the function failed, or a file was rejected.
# They show in the CloudWatch console; no notification target yet.
# ---------------------------------------------------------------
resource "aws_cloudwatch_metric_alarm" "lambda_errors" {
  alarm_name          = "${var.project_name}-lambda-errors"
  alarm_description   = "The processing Lambda failed: crash, timeout, or gave up after retries"
  namespace           = "AWS/Lambda"
  metric_name         = "Errors"
  dimensions          = { FunctionName = aws_lambda_function.process.function_name }
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching" # no uploads is normal, not an alarm
}

# Rejected files are handled, not errors, so the alarm above never sees them.
# handler.py logs one JSON line per file; count the rejections.
resource "aws_cloudwatch_log_metric_filter" "rejected_files" {
  name           = "${var.project_name}-rejected-files"
  log_group_name = aws_cloudwatch_log_group.lambda.name
  pattern        = "{ ($.event = \"bad_file\") || ($.event = \"conflict\") || ($.event = \"unknown_student\") || ($.event = \"bad_rules_file\") }"

  metric_transformation {
    name      = "RejectedFiles"
    namespace = "DriveCoach"
    value     = "1"
  }
}

resource "aws_cloudwatch_metric_alarm" "rejected_files" {
  alarm_name          = "${var.project_name}-rejected-files"
  alarm_description   = "A lesson file was malformed, conflicted with a stored lesson or named an unknown student, or a rules file was invalid"
  namespace           = "DriveCoach"
  metric_name         = "RejectedFiles"
  statistic           = "Sum"
  period              = 300
  evaluation_periods  = 1
  threshold           = 1
  comparison_operator = "GreaterThanOrEqualToThreshold"
  treat_missing_data  = "notBreaching"
}
