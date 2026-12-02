"""AWS Lambda entry point.

Runs the checks, publishes a FailedChecks metric to CloudWatch, and saves a JSON
report to S3. The CloudWatch alarm (see terraform/main.tf) sends the alert to SNS.
Clients are passed in so tests can use fakes instead of boto3.
"""
from __future__ import annotations

import json
import os
from datetime import datetime, timezone

try:  # package import (tests)
    from .checker import build_alert_text, parse_targets, run_checks, summarize
except ImportError:  # flat import (Lambda zip has the files at the top level)
    from checker import build_alert_text, parse_targets, run_checks, summarize  # type: ignore


def _boto_client(name: str):
    import boto3  # imported here so local tests do not need boto3

    return boto3.client(name, endpoint_url=os.environ.get("AWS_ENDPOINT_URL") or None)


# Terraform sets both of these, so a KeyError here means the function was invoked some other
# way: by hand in the console, by a test harness, or from a half-applied stack. "KeyError:
# 'REPORT_BUCKET'" in a CloudWatch log line tells that reader nothing about what to set or
# where it normally comes from, and it is the first thing anyone sees when they try the
# function on its own.
def _required(name: str) -> str:
    try:
        return os.environ[name]
    except KeyError:
        raise RuntimeError(
            f"{name} is not set. Terraform sets it on the function "
            f"(see terraform/main.tf); set it by hand to run the handler outside the stack."
        ) from None


def handler(event, context, cloudwatch=None, s3=None, now=None):
    targets = parse_targets(_required("TARGETS"))
    namespace = os.environ.get("METRIC_NAMESPACE", "CloudIacMonitoring")
    bucket = _required("REPORT_BUCKET")

    results = run_checks(targets)
    summary = summarize(results)
    moment = now or datetime.now(timezone.utc)
    stamp = moment.strftime("%Y-%m-%dT%H-%M-%SZ")
    summary["checked_at"] = moment.isoformat()

    # The alarm pages on a number. It cannot say which URL broke, and until now nothing else
    # did either: build_alert_text existed, was tested, and was called from nowhere, so the
    # only way to find the cause was to open the report in S3 and read the JSON. Writing it
    # to the log puts the answer in the place the alarm email already sends people, and
    # keeping it in the report means the answer is still there a week later.
    alert = build_alert_text(results)
    summary["alert"] = alert
    print(alert or f"all {summary['total']} health checks passed")

    cloudwatch = cloudwatch or _boto_client("cloudwatch")
    s3 = s3 or _boto_client("s3")

    cloudwatch.put_metric_data(
        Namespace=namespace,
        MetricData=[
            {"MetricName": "FailedChecks", "Value": summary["failed"], "Unit": "Count"},
            {"MetricName": "TotalChecks", "Value": summary["total"], "Unit": "Count"},
        ],
    )
    s3.put_object(
        Bucket=bucket,
        Key=f"reports/{stamp}.json",
        Body=json.dumps(summary, indent=2).encode("utf-8"),
        ContentType="application/json",
    )
    return {"failed": summary["failed"], "total": summary["total"]}
