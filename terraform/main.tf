# Small monitoring stack: a scheduled Lambda checks URLs, writes a report to S3,
# and publishes a metric. A CloudWatch alarm on that metric notifies an SNS topic.

# ---------- Report storage ----------
# S3 bucket names are global across every AWS account, not per account or per region, so
# "iacmon-reports" is almost certainly taken: the first thing anyone cloning this repo saw
# was terraform apply failing with BucketAlreadyExists, on the default settings, before they
# had changed anything. The suffix makes the name theirs. It is kept out of the prefix so the
# bucket is still recognisable in a console listing.
resource "random_id" "bucket_suffix" {
  byte_length = 4
}

resource "aws_s3_bucket" "reports" {
  bucket        = "${var.name_prefix}-reports-${random_id.bucket_suffix.hex}"
  force_destroy = true
}

resource "aws_s3_bucket_public_access_block" "reports" {
  bucket                  = aws_s3_bucket.reports.id
  block_public_acls       = true
  block_public_policy     = true
  ignore_public_acls      = true
  restrict_public_buckets = true
}

resource "aws_s3_bucket_versioning" "reports" {
  bucket = aws_s3_bucket.reports.id
  versioning_configuration {
    status = "Enabled"
  }
}

resource "aws_s3_bucket_server_side_encryption_configuration" "reports" {
  bucket = aws_s3_bucket.reports.id
  rule {
    apply_server_side_encryption_by_default {
      sse_algorithm = "AES256"
    }
  }
}

resource "aws_s3_bucket_lifecycle_configuration" "reports" {
  bucket = aws_s3_bucket.reports.id
  rule {
    id     = "expire-old-reports"
    status = "Enabled"
    filter {
      prefix = "reports/"
    }
    expiration {
      days = 30
    }
  }

  # Versioning is on, so "expiration" does not delete anything. It writes a delete marker and
  # the report becomes a noncurrent version, which is kept for ever: the rule named
  # expire-old-reports was freeing no storage at all, and the bucket grew by one object every
  # five minutes with nothing ever leaving it. Noncurrent versions need their own rule, and the
  # delete markers left behind by the first rule need cleaning up or they accumulate too.
  rule {
    id     = "expire-noncurrent-reports"
    status = "Enabled"
    filter {
      prefix = "reports/"
    }
    noncurrent_version_expiration {
      noncurrent_days = 7
    }
  }

  rule {
    id     = "clean-up-delete-markers"
    status = "Enabled"
    filter {}
    expiration {
      expired_object_delete_marker = true
    }
  }

  rule {
    id     = "abort-incomplete-uploads"
    status = "Enabled"
    filter {}
    abort_incomplete_multipart_upload {
      days_after_initiation = 1
    }
  }
}

# ---------- Alerts ----------
resource "aws_sns_topic" "alerts" {
  name = "${var.name_prefix}-alerts"
}

resource "aws_sns_topic_subscription" "email" {
  count     = var.alert_email == "" ? 0 : 1
  topic_arn = aws_sns_topic.alerts.arn
  protocol  = "email"
  endpoint  = var.alert_email
}

# ---------- Lambda ----------
data "archive_file" "checker" {
  type        = "zip"
  source_dir  = "${path.module}/../healthcheck"
  output_path = "${path.module}/build/checker.zip"
  excludes    = ["__pycache__", "__init__.py"]
}

data "aws_iam_policy_document" "assume" {
  statement {
    actions = ["sts:AssumeRole"]
    principals {
      type        = "Service"
      identifiers = ["lambda.amazonaws.com"]
    }
  }
}

resource "aws_iam_role" "checker" {
  name               = "${var.name_prefix}-checker"
  assume_role_policy = data.aws_iam_policy_document.assume.json
}

# Least privilege: write logs, write reports to one bucket, publish metrics.
data "aws_iam_policy_document" "checker" {
  statement {
    actions   = ["logs:CreateLogStream", "logs:PutLogEvents"]
    resources = ["${aws_cloudwatch_log_group.checker.arn}:*"]
  }
  statement {
    actions   = ["s3:PutObject"]
    resources = ["${aws_s3_bucket.reports.arn}/reports/*"]
  }
  statement {
    actions   = ["cloudwatch:PutMetricData"]
    resources = ["*"]
    condition {
      test     = "StringEquals"
      variable = "cloudwatch:namespace"
      values   = [local.metric_namespace]
    }
  }
}

resource "aws_iam_role_policy" "checker" {
  name   = "${var.name_prefix}-checker"
  role   = aws_iam_role.checker.id
  policy = data.aws_iam_policy_document.checker.json
}

locals {
  metric_namespace = "CloudIacMonitoring"

  # Minutes between runs, read out of the schedule expression so the alarm cannot drift away
  # from it. A rate() in hours is converted; anything else (a cron expression) falls back to
  # five, which is what the default schedule is.
  schedule_minutes = (
    can(regex("^rate\\((\\d+) minutes?\\)$", var.schedule_expression))
    ? tonumber(regex("^rate\\((\\d+) minutes?\\)$", var.schedule_expression)[0])
    : can(regex("^rate\\((\\d+) hours?\\)$", var.schedule_expression))
    ? tonumber(regex("^rate\\((\\d+) hours?\\)$", var.schedule_expression)[0]) * 60
    : 5
  )

  # Two schedule intervals, so a healthy run always lands inside the window.
  alarm_period_seconds = local.schedule_minutes * 2 * 60

  # These four mirror the constants in healthcheck/checker.py. tests/test_checker.py asserts
  # they still agree, because the point of deriving the timeout is lost if the numbers drift.
  check_timeout_seconds     = 5
  check_retry_delay_seconds = 0.5
  check_max_workers         = 8
  check_retries             = 1

  # The checker runs eight at a time and retries a failed connection once, so the worst case
  # is one batch after another, each one timing out twice with a pause between.
  #
  # This used to be a fixed 30 seconds with a comment claiming eight workers kept any sensible
  # list inside it. That was true before the retry went in and nobody redid the arithmetic: the
  # retry roughly doubled the worst case, and from seventeen targets up a run where everything
  # is unreachable is killed by the timeout. A killed function publishes no metric and writes
  # no report, so the one run with the most to say says nothing, and the alarm fires on missing
  # data with nothing behind it to read. Deriving it means adding targets cannot quietly
  # reintroduce that.
  check_batches = ceil(length(var.targets) / local.check_max_workers)
  worst_case_seconds = local.check_batches * (
    (local.check_retries + 1) * local.check_timeout_seconds
    + local.check_retries * local.check_retry_delay_seconds
  )
  # Cold start, boto3 import, the metric call and the S3 write. Generous on purpose: the cost
  # of a timeout that is too long is a slower failure, and the cost of one that is too short is
  # no data at all.
  lambda_overhead_seconds = 10
  lambda_timeout_seconds  = min(900, ceil(local.worst_case_seconds) + local.lambda_overhead_seconds)
}

resource "aws_cloudwatch_log_group" "checker" {
  name              = "/aws/lambda/${var.name_prefix}-checker"
  retention_in_days = 14
}

resource "aws_lambda_function" "checker" {
  function_name    = "${var.name_prefix}-checker"
  role             = aws_iam_role.checker.arn
  runtime          = "python3.12"
  handler          = "lambda_handler.handler"
  filename         = data.archive_file.checker.output_path
  source_code_hash = data.archive_file.checker.output_base64sha256
  timeout          = local.lambda_timeout_seconds
  memory_size      = 128

  lifecycle {
    precondition {
      # A run that outlasts its schedule overlaps the next one, and two checkers publishing
      # the same metric in the same window makes the alarm unreadable.
      condition     = local.lambda_timeout_seconds < local.schedule_minutes * 60
      error_message = "Too many targets for this schedule: the worst case run would outlast the gap between runs. Check fewer URLs, or use a slower schedule_expression."
    }
  }

  environment {
    variables = {
      TARGETS          = jsonencode(var.targets)
      REPORT_BUCKET    = aws_s3_bucket.reports.bucket
      METRIC_NAMESPACE = local.metric_namespace
      AWS_ENDPOINT_URL = var.use_localstack ? "http://host.docker.internal:4566" : ""
    }
  }

  depends_on = [aws_cloudwatch_log_group.checker]
}

# ---------- Schedule ----------
resource "aws_cloudwatch_event_rule" "schedule" {
  name                = "${var.name_prefix}-schedule"
  schedule_expression = var.schedule_expression
}

resource "aws_cloudwatch_event_target" "checker" {
  rule = aws_cloudwatch_event_rule.schedule.name
  arn  = aws_lambda_function.checker.arn
}

resource "aws_lambda_permission" "events" {
  statement_id  = "AllowEventBridgeInvoke"
  action        = "lambda:InvokeFunction"
  function_name = aws_lambda_function.checker.function_name
  principal     = "events.amazonaws.com"
  source_arn    = aws_cloudwatch_event_rule.schedule.arn
}

# ---------- Alarm ----------
# Missing data counts as breaching, so a Lambda that stops running also alerts. That makes the
# period the most important number here: it has to be long enough that a healthy run always
# lands inside it. The period used to equal the schedule interval exactly, which looks tidy and
# is wrong. EventBridge fires "about" every five minutes, not on the CloudWatch period boundary,
# so the two drift: one window gets two datapoints and the next gets none, the empty one is
# treated as breaching, and a perfectly healthy stack pages someone and then sends an OK email
# when the next datapoint lands. Two intervals per window means a window is only empty when the
# checker really has stopped. The cost is that a failure is noticed in up to ten minutes rather
# than five, which is the right trade for an alarm people are meant to keep believing.
resource "aws_cloudwatch_metric_alarm" "failed_checks" {
  alarm_name          = "${var.name_prefix}-failed-checks"
  alarm_description   = "One or more health checks failed, or the checker stopped reporting."
  namespace           = local.metric_namespace
  metric_name         = "FailedChecks"
  statistic           = "Maximum"
  period              = local.alarm_period_seconds
  evaluation_periods  = 1
  datapoints_to_alarm = 1
  threshold           = 0
  comparison_operator = "GreaterThanThreshold"
  treat_missing_data  = "breaching"
  alarm_actions       = [aws_sns_topic.alerts.arn]
  ok_actions          = [aws_sns_topic.alerts.arn]
}
