"""Offline checks on the Terraform files. They run without Terraform or AWS."""
from pathlib import Path

import pytest

hcl2 = pytest.importorskip("hcl2")

TF_DIR = Path(__file__).resolve().parent.parent / "terraform"


def clean(value):
    """Newer python-hcl2 versions keep quotes around names; older ones do not."""
    if isinstance(value, str):
        return value.strip('"')
    if isinstance(value, list):
        return [clean(v) for v in value]
    if isinstance(value, dict):
        return {clean(k): clean(v) for k, v in value.items()}
    return value


def load_all():
    merged = {}
    for f in sorted(TF_DIR.glob("*.tf")):
        with open(f) as fh:
            data = hcl2.load(fh)
        for key, val in data.items():
            merged.setdefault(key, []).extend(clean(val if isinstance(val, list) else [val]))
    return merged


def resource_types(merged):
    types = set()
    for block in merged.get("resource", []):
        types.update(block.keys())
    return types


def test_all_tf_files_parse():
    assert list(TF_DIR.glob("*.tf")), "no .tf files found"
    load_all()


def test_expected_resources_exist():
    types = resource_types(load_all())
    for expected in [
        "aws_s3_bucket",
        "aws_sns_topic",
        "aws_lambda_function",
        "aws_cloudwatch_metric_alarm",
        "aws_cloudwatch_event_rule",
        "aws_iam_role",
    ]:
        assert expected in types


def test_bucket_is_locked_down():
    types = resource_types(load_all())
    assert "aws_s3_bucket_public_access_block" in types
    assert "aws_s3_bucket_server_side_encryption_configuration" in types


def test_every_variable_has_a_description():
    variables = load_all().get("variable", [])
    assert variables, "no variables found"
    for block in variables:
        for name, body in block.items():
            assert body.get("description"), f"variable {name} has no description"


def test_localstack_is_off_by_default():
    found = False
    for block in load_all().get("variable", []):
        if "use_localstack" in block:
            found = True
            default = block["use_localstack"]["default"]
            default = default[0] if isinstance(default, list) else default
            assert default is False or str(default).lower() == "false"
    assert found, "use_localstack variable not found"


def _alarm():
    for block in load_all().get("resource", []):
        if "aws_cloudwatch_metric_alarm" in block:
            return next(iter(block["aws_cloudwatch_metric_alarm"].values()))
    raise AssertionError("no metric alarm found")


def test_the_alarm_period_is_derived_from_the_schedule():
    # It used to be a literal 300, the same as the schedule interval. EventBridge does not
    # fire on CloudWatch period boundaries, so windows drifted: one got two datapoints and
    # the next got none, and an empty window is treated as breaching. A healthy stack paged.
    period = str(_alarm()["period"])
    assert "local.alarm_period_seconds" in period, (
        f"the alarm period should follow the schedule, not be hard-coded: {period}"
    )


def test_the_alarm_still_treats_a_silent_checker_as_a_failure():
    alarm = _alarm()
    assert clean(alarm["treat_missing_data"]) == "breaching"
    assert int(alarm["evaluation_periods"]) == 1


def test_the_report_bucket_name_is_made_unique():
    # S3 bucket names are global across every AWS account, so a fixed "iacmon-reports" is
    # almost certainly taken and terraform apply failed on the default settings.
    merged = load_all()
    bucket = None
    for block in merged.get("resource", []):
        if "aws_s3_bucket" in block:
            bucket = next(iter(block["aws_s3_bucket"].values()))["bucket"]
    assert bucket is not None, "no S3 bucket found"
    assert "random_id" in str(bucket), f"bucket name needs a unique suffix: {bucket}"


def _variable(name):
    for block in load_all().get("variable", []):
        if name in block:
            return block[name]
    raise AssertionError(f"variable {name} not found")


@pytest.mark.parametrize("name", ["targets", "schedule_expression", "alert_email", "name_prefix"])
def test_the_risky_variables_are_validated(name):
    """Each of these used to apply cleanly and fail later: at the end of the apply, or in
    the Lambda on every run afterwards. Terraform can catch all of them in a second."""
    assert _variable(name).get("validation"), f"variable {name} accepts anything"


def test_every_validation_explains_itself():
    for block in load_all().get("variable", []):
        for name, body in block.items():
            for rule in body.get("validation", []):
                message = clean(rule.get("error_message", ""))
                assert message.endswith("."), f"{name}: error_message is not a sentence"
                assert len(message) > 30, f"{name}: error_message says too little: {message!r}"


def test_a_target_url_cannot_contain_whitespace():
    """A scheme is not enough. "http://exa mple.com" passes the scheme check and the
    checker's own parsing, then raises InvalidURL at request time. The checker survives it
    now, but a URL nobody can fetch belongs in a plan error rather than in an alert."""
    merged = load_all()
    rules = []
    for block in merged.get("variable", []):
        if "targets" in block:
            rules = block["targets"].get("validation", [])
    conditions = " ".join(str(r.get("condition", "")) for r in rules)
    assert "[[:space:]]" in conditions, "nothing rejects a url with a space in it"


def lifecycle_rules():
    for block in load_all().get("resource", []):
        for name, body in block.get("aws_s3_bucket_lifecycle_configuration", {}).items():
            rules = body.get("rule", [])
            return name, rules if isinstance(rules, list) else [rules]
    return None, []


def test_the_bucket_has_a_lifecycle_configuration():
    name, rules = lifecycle_rules()
    assert name, "no lifecycle configuration on the report bucket"
    assert rules


def test_noncurrent_versions_are_expired_too():
    """Versioning is enabled, so an expiration rule writes a delete marker and keeps the old
    version for ever. Without this rule the reports were never actually deleted and the
    bucket grew by one object every run, which is the opposite of what expire-old-reports
    looks like it does."""
    _, rules = lifecycle_rules()
    assert any("noncurrent_version_expiration" in r for r in rules), (
        "current versions expire but noncurrent ones are kept for ever"
    )


def test_the_delete_markers_are_cleaned_up():
    """Expiring a current version on a versioned bucket leaves a delete marker behind."""
    _, rules = lifecycle_rules()
    markers = [r for r in rules
               if str(r.get("expiration", "")).find("expired_object_delete_marker") >= 0]
    assert markers, "nothing removes the delete markers the expiration rule creates"


def test_versioning_is_still_on():
    """The rules above only make sense while it is. If versioning is ever turned off, they
    are harmless, but this test should be the thing that makes someone check."""
    assert "aws_s3_bucket_versioning" in resource_types(load_all())
