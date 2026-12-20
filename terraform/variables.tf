variable "aws_region" {
  description = "AWS region."
  type        = string
  default     = "us-east-1"
}

variable "name_prefix" {
  description = "Prefix for resource names. Becomes part of the S3 bucket name, so S3 rules apply."
  type        = string
  default     = "iacmon"

  validation {
    # The prefix ends up in an S3 bucket name, where uppercase and underscores are illegal.
    # Without this, apply ran for a minute and then failed on InvalidBucketName.
    condition     = can(regex("^[a-z0-9][a-z0-9-]{1,44}[a-z0-9]$", var.name_prefix))
    error_message = "name_prefix must be 3 to 46 lowercase letters, digits or hyphens, and start and end with a letter or digit (it becomes part of the S3 bucket name)."
  }
}

variable "targets" {
  description = "URLs to check. expected_status and max_latency_ms are optional."
  type = list(object({
    name             = string
    url              = string
    expected_status  = optional(number, 200)
    max_latency_ms   = optional(number, 2000)
    follow_redirects = optional(bool, true)
  }))
  default = [
    { name = "example", url = "https://example.com" },
  ]

  validation {
    # An empty list applies cleanly and then fails inside the Lambda on every run. The alarm
    # treats a silent checker as breaching, so the stack pages every ten minutes about a
    # mistake Terraform could have caught in a second.
    condition     = length(var.targets) > 0
    error_message = "targets must list at least one URL, or the checker fails on every run."
  }

  validation {
    condition     = alltrue([for t in var.targets : can(regex("^https?://", t.url))])
    error_message = "every target url must start with http:// or https://."
  }

  validation {
    # A scheme is not enough. "http://exa mple.com" passes the check above and passes the
    # checker's own parsing, then raises http.client.InvalidURL at request time, which is not
    # an OSError and so took down the whole run. The checker now reports it as one failed
    # target, but a URL nobody can fetch belongs in a plan error, not in an alert at 3am.
    condition     = alltrue([for t in var.targets : !can(regex("[[:space:]]", t.url))])
    error_message = "a target url cannot contain spaces or other whitespace; check for a typo or a line break pasted into the list."
  }

  validation {
    condition     = alltrue([for t in var.targets : trimspace(t.name) != ""])
    error_message = "every target needs a name; it is what the alert and the report call it."
  }

  validation {
    condition     = length(distinct([for t in var.targets : t.name])) == length(var.targets)
    error_message = "target names must be unique, or two rows in the report mean the same thing."
  }

  validation {
    condition     = alltrue([for t in var.targets : t.expected_status >= 100 && t.expected_status <= 599])
    error_message = "expected_status must be a real HTTP status, between 100 and 599."
  }

  validation {
    condition     = alltrue([for t in var.targets : t.max_latency_ms >= 1])
    error_message = "max_latency_ms must be at least 1; zero makes every check fail as too slow."
  }

  validation {
    # Redirects are followed by default, so the 3xx is resolved before anything compares the
    # status and the check could never pass. Expecting one means you want to see it.
    condition = alltrue([
      for t in var.targets :
      t.expected_status < 300 || t.expected_status >= 400 || !t.follow_redirects
    ])
    error_message = "a target expecting a 3xx must set follow_redirects = false, or the redirect is followed and the check can never see the status it is waiting for."
  }
}

variable "alert_email" {
  description = "Email for alerts. Leave empty to skip the subscription."
  type        = string
  default     = ""

  validation {
    # SNS rejects a malformed address at apply, after the rest of the stack is already up.
    condition     = var.alert_email == "" || can(regex("^[^@\\s]+@[^@\\s.]+\\.[^@\\s]+$", var.alert_email))
    error_message = "alert_email must be an email address, or empty to skip the subscription."
  }
}

variable "schedule_expression" {
  description = "How often the checker runs, as an EventBridge rate() expression."
  type        = string
  default     = "rate(5 minutes)"

  validation {
    # The alarm period is read out of this string. A cron() expression is valid to
    # EventBridge but unreadable here, and the fallback was five minutes: an hourly cron got
    # a ten minute alarm window, so the alarm sat in ALARM for fifty minutes of every hour.
    # rate() only, so the window always matches the schedule.
    condition     = can(regex("^rate\\([1-9][0-9]* (minute|minutes|hour|hours)\\)$", var.schedule_expression))
    error_message = "schedule_expression must be a rate() expression in minutes or hours, such as rate(5 minutes) or rate(1 hour). The alarm period is derived from it, so cron() is not supported."
  }

  validation {
    # The alarm period is two intervals, and CloudWatch caps a period at one day. Anything
    # slower than twelve hours produced an alarm AWS refuses to create, at the end of an
    # apply that had already built everything else.
    #
    # Two independent clauses rather than a chained conditional: checkov's HCL parser gives
    # up on the chained form, and a file it cannot parse is a file none of its checks run
    # against. It still exits 0, so the only clue is "Parsing errors: 1" in the output.
    condition = alltrue([
      !can(regex("^rate\\([1-9][0-9]* (minute|minutes)\\)$", var.schedule_expression)) || tonumber(regex("^rate\\(([1-9][0-9]*) ", var.schedule_expression)[0]) <= 720,
      !can(regex("^rate\\([1-9][0-9]* (hour|hours)\\)$", var.schedule_expression)) || tonumber(regex("^rate\\(([1-9][0-9]*) ", var.schedule_expression)[0]) <= 12,
    ])
    error_message = "schedule_expression must be rate(1 hour) or faster than rate(12 hours); the alarm period is two intervals and CloudWatch caps a period at one day."
  }
}

variable "use_localstack" {
  description = "Point the AWS provider at LocalStack with fake credentials (no real AWS needed)."
  type        = bool
  default     = false
}

variable "localstack_endpoint" {
  description = "LocalStack edge URL, used only when use_localstack is true."
  type        = string
  default     = "http://localhost:4566"
}
