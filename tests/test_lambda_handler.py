import json
from datetime import UTC, datetime

import pytest

from healthcheck import lambda_handler
from healthcheck.checker import CheckResult


class FakeCW:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kw):
        self.calls.append(kw)


class FakeS3:
    def __init__(self):
        self.calls = []

    def put_object(self, **kw):
        self.calls.append(kw)


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv(
        "TARGETS",
        json.dumps([{"name": "a", "url": "http://a"}, {"name": "b", "url": "http://b"}]),
    )
    monkeypatch.setenv("REPORT_BUCKET", "my-bucket")
    monkeypatch.setenv("METRIC_NAMESPACE", "TestNS")


def fake_results(failed):
    return lambda targets: [
        CheckResult(t.name, t.url, ok=(i >= failed), status_code=200, latency_ms=5,
                    error=None if i >= failed else "boom")
        for i, t in enumerate(targets)
    ]


def run(monkeypatch, failed):
    monkeypatch.setattr(lambda_handler, "run_checks", fake_results(failed))
    cw, s3 = FakeCW(), FakeS3()
    out = lambda_handler.handler({}, None, cloudwatch=cw, s3=s3,
                                 now=datetime(2026, 1, 2, 3, 4, 5, tzinfo=UTC))
    return out, cw, s3


def test_publishes_failed_count_metric(env, monkeypatch):
    out, cw, _ = run(monkeypatch, failed=1)
    assert out == {"failed": 1, "total": 2}
    call = cw.calls[0]
    assert call["Namespace"] == "TestNS"
    values = {m["MetricName"]: m["Value"] for m in call["MetricData"]}
    assert values == {"FailedChecks": 1, "TotalChecks": 2}


def test_zero_failures_still_publishes_metric(env, monkeypatch):
    # The alarm treats missing data as breaching, so a healthy run must still report 0.
    _, cw, _ = run(monkeypatch, failed=0)
    values = {m["MetricName"]: m["Value"] for m in cw.calls[0]["MetricData"]}
    assert values["FailedChecks"] == 0


def test_report_saved_to_s3(env, monkeypatch):
    _, _, s3 = run(monkeypatch, failed=2)
    put = s3.calls[0]
    assert put["Bucket"] == "my-bucket"
    assert put["Key"] == "reports/2026-01-02T03-04-05Z.json"
    body = json.loads(put["Body"])
    assert body["failed"] == 2 and len(body["results"]) == 2


def test_bad_targets_env_raises(monkeypatch):
    monkeypatch.setenv("TARGETS", "nope")
    monkeypatch.setenv("REPORT_BUCKET", "b")
    with pytest.raises(ValueError):
        lambda_handler.handler({}, None, cloudwatch=FakeCW(), s3=FakeS3())



def test_a_failing_run_logs_which_target_failed(env, monkeypatch, capsys):
    """The alarm pages on a count. The log has to carry the cause."""
    run(monkeypatch, failed=1)
    logged = capsys.readouterr().out
    assert "1 of 2 health checks failed" in logged
    assert "a (http://a): boom" in logged


def test_a_passing_run_says_so_rather_than_nothing(env, monkeypatch, capsys):
    run(monkeypatch, failed=0)
    assert "all 2 health checks passed" in capsys.readouterr().out


def test_the_report_carries_the_cause_and_the_time(env, monkeypatch):
    _, _, s3 = run(monkeypatch, failed=1)
    body = json.loads(s3.calls[0]["Body"].decode())
    assert "a (http://a): boom" in body["alert"]
    assert body["checked_at"] == "2026-01-02T03:04:05+00:00"


def test_a_clean_run_records_no_alert(env, monkeypatch):
    _, _, s3 = run(monkeypatch, failed=0)
    assert json.loads(s3.calls[0]["Body"].decode())["alert"] is None


@pytest.mark.parametrize("missing", ["TARGETS", "REPORT_BUCKET"])
def test_a_missing_setting_says_what_is_missing(monkeypatch, missing):
    # It used to be a bare "KeyError: 'REPORT_BUCKET'" in the log.
    monkeypatch.setenv("TARGETS", json.dumps([{"name": "a", "url": "http://a"}]))
    monkeypatch.setenv("REPORT_BUCKET", "b")
    monkeypatch.delenv(missing)
    with pytest.raises(RuntimeError) as caught:
        lambda_handler.handler({}, None, cloudwatch=FakeCW(), s3=FakeS3())
    assert missing in str(caught.value) and "main.tf" in str(caught.value)


def test_the_bucket_is_checked_before_the_checks_run(monkeypatch):
    """No point spending thirty seconds of checks on a report with nowhere to go."""
    ran = []
    monkeypatch.setattr(lambda_handler, "run_checks", lambda targets: ran.append(targets) or [])
    monkeypatch.setenv("TARGETS", json.dumps([{"name": "a", "url": "http://a"}]))
    monkeypatch.delenv("REPORT_BUCKET", raising=False)
    with pytest.raises(RuntimeError):
        lambda_handler.handler({}, None, cloudwatch=FakeCW(), s3=FakeS3())
    assert ran == []
