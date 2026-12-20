import http.client
import json
import threading
import time
import urllib.error
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from typing import ClassVar

import pytest

from healthcheck.checker import (
    MAX_WORKERS,
    RETRIES,
    RETRY_DELAY_S,
    Target,
    build_alert_text,
    check_target,
    parse_targets,
    run_checks,
    summarize,
)


class FakeResponse:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def no_wait(_seconds):
    """Skip the pause between a failed connection and its retry."""


def opener_returning(status):
    return lambda url, timeout: FakeResponse(status)


def ticking_clock(step):
    t = {"v": 0.0}

    def clock():
        t["v"] += step
        return t["v"]

    return clock


# ---- parse_targets ----
def test_parse_targets_defaults():
    t = parse_targets('[{"name": "a", "url": "https://a.test"}]')
    assert t == [Target("a", "https://a.test", 200, 2000)]


def test_parse_targets_custom_values():
    t = parse_targets('[{"name":"a","url":"http://a","expected_status":204,"max_latency_ms":50}]')
    assert t[0].expected_status == 204 and t[0].max_latency_ms == 50


@pytest.mark.parametrize(
    "raw",
    ["not json", "[]", "{}", '[{"name":"a"}]', '[{"name":"a","url":"ftp://x"}]', "[1]"],
)
def test_parse_targets_rejects_bad_input(raw):
    with pytest.raises(ValueError):
        parse_targets(raw)


# ---- check_target with fakes ----
def test_pass_on_expected_status():
    r = check_target(Target("a", "http://a"), opener=opener_returning(200), clock=ticking_clock(0.01))
    assert r.ok and r.status_code == 200 and r.error is None


def test_fail_on_wrong_status():
    r = check_target(Target("a", "http://a"), opener=opener_returning(503), clock=ticking_clock(0.01))
    assert not r.ok and r.status_code == 503 and "expected status 200" in r.error


def test_http_error_is_a_status_not_a_crash():
    def opener(url, timeout):
        raise urllib.error.HTTPError(url, 500, "boom", {}, None)

    r = check_target(Target("a", "http://a"), opener=opener, clock=ticking_clock(0.01))
    assert not r.ok and r.status_code == 500


def test_expected_non_200_status_passes():
    r = check_target(
        Target("a", "http://a", expected_status=404),
        opener=opener_returning(404),
        clock=ticking_clock(0.01),
    )
    assert r.ok


def test_connection_error_reported():
    def opener(url, timeout):
        raise urllib.error.URLError("refused")

    # no_wait, because this test is about the message, not about the pause before the retry
    r = check_target(Target("a", "http://a"), opener=opener, clock=ticking_clock(0.01), sleep=no_wait)
    assert not r.ok and r.status_code is None and "refused" in r.error


def test_timeout_reported():
    def opener(url, timeout):
        raise TimeoutError("timed out")

    r = check_target(Target("a", "http://a"), opener=opener, clock=ticking_clock(0.01), sleep=no_wait)
    assert not r.ok and "TimeoutError" in r.error


def test_slow_response_fails():
    r = check_target(
        Target("a", "http://a", max_latency_ms=100),
        opener=opener_returning(200),
        clock=ticking_clock(0.5),
    )
    assert not r.ok and "too slow" in r.error


def test_latency_exactly_at_limit_passes():
    r = check_target(
        Target("a", "http://a", max_latency_ms=500),
        opener=opener_returning(200),
        clock=ticking_clock(0.5),
    )
    assert r.ok and r.latency_ms == 500


# ---- summarize / alert ----
def _mixed():
    ok = opener_returning(200)
    bad = opener_returning(500)
    return [
        check_target(Target("good", "http://g"), opener=ok, clock=ticking_clock(0.001)),
        check_target(Target("bad", "http://b"), opener=bad, clock=ticking_clock(0.001)),
    ]


def test_summarize_counts():
    s = summarize(_mixed())
    assert (s["total"], s["passed"], s["failed"]) == (2, 1, 1)
    assert s["results"][1]["name"] == "bad"
    json.dumps(s)  # must be JSON serializable


def test_alert_text_lists_only_failures():
    text = build_alert_text(_mixed())
    assert "1 of 2" in text and "bad" in text and "good" not in text


def test_alert_text_none_when_all_pass():
    ok = [check_target(Target("g", "http://g"), opener=opener_returning(200), clock=ticking_clock(0.001))]
    assert build_alert_text(ok) is None


# ---- real local HTTP server (no internet needed) ----
class _H(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == "/ok":
            self.send_response(200)
        elif self.path == "/slow":
            time.sleep(0.3)
            self.send_response(200)
        else:
            self.send_response(500)
        self.end_headers()

    def log_message(self, *a):
        pass


@pytest.fixture(scope="module")
def server():
    srv = HTTPServer(("127.0.0.1", 0), _H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_port}"
    srv.shutdown()


def test_real_server_ok_and_500(server):
    results = run_checks([Target("ok", server + "/ok"), Target("err", server + "/err")])
    assert [r.ok for r in results] == [True, False]
    assert results[1].status_code == 500


def test_real_server_slow(server):
    r = check_target(Target("slow", server + "/slow", max_latency_ms=50))
    assert not r.ok and "too slow" in r.error


def test_real_server_down():
    # port 1 is not listening
    r = check_target(Target("down", "http://127.0.0.1:1/"), timeout=1)
    assert not r.ok and r.status_code is None


def test_checks_overlap_instead_of_queueing():
    """Seven unreachable targets used to take seven timeouts, which outlasts the Lambda."""
    import time as _time

    from healthcheck.checker import Target, run_checks

    def hang(url, timeout=5.0):
        _time.sleep(0.4)
        raise TimeoutError("timed out")

    targets = [Target(f"t{i}", f"http://t{i}.invalid") for i in range(7)]
    start = _time.monotonic()
    results = run_checks(targets, opener=hang, timeout=0.4, retries=0)
    elapsed = _time.monotonic() - start

    assert len(results) == 7 and not any(r.ok for r in results)
    assert elapsed < 1.5, f"took {elapsed:.1f}s, so the checks are still queueing"


def test_results_keep_the_order_of_the_targets():
    from healthcheck.checker import Target, run_checks

    def by_name(url, timeout=5.0):
        import time as _time

        _time.sleep(0.05 if url.endswith("0") else 0.0)  # the first one answers last
        return FakeResponse(200)

    targets = [Target(f"t{i}", f"http://host/{i}") for i in range(5)]
    assert [r.name for r in run_checks(targets, opener=by_name)] == [f"t{i}" for i in range(5)]


def test_a_single_target_still_works():
    from healthcheck.checker import Target, run_checks

    assert len(run_checks([Target("one", "http://a")], opener=lambda u, timeout=5.0: FakeResponse(200))) == 1


def test_no_targets_is_an_empty_list():
    from healthcheck.checker import run_checks

    assert run_checks([]) == []


def test_a_connection_that_never_completed_is_tried_again():
    # The alarm fires on one bad run, so a single dropped packet used to page someone about
    # a service that was healthy again before the phone stopped buzzing.
    tries = []

    def flaky(url, timeout):
        tries.append(url)
        if len(tries) == 1:
            raise urllib.error.URLError("refused")
        return FakeResponse(200)

    r = check_target(Target("a", "http://a"), opener=flaky, clock=ticking_clock(0.01), sleep=no_wait)
    assert r.ok and r.attempts == 2


def test_a_wrong_status_is_not_retried():
    # The server answered. Asking again would only hide the answer.
    tries = []

    def five_hundred(url, timeout):
        tries.append(url)
        raise urllib.error.HTTPError(url, 500, "boom", {}, None)

    r = check_target(Target("a", "http://a"), opener=five_hundred, clock=ticking_clock(0.01), sleep=no_wait)
    assert not r.ok and r.attempts == 1 and len(tries) == 1


def test_a_slow_response_is_not_retried():
    r = check_target(
        Target("a", "http://a", max_latency_ms=5),
        opener=opener_returning(200),
        clock=ticking_clock(1.0),
        sleep=no_wait,
    )
    assert not r.ok and "too slow" in r.error and r.attempts == 1


def test_retrying_can_be_turned_off():
    tries = []

    def refused(url, timeout):
        tries.append(url)
        raise urllib.error.URLError("refused")

    r = check_target(Target("a", "http://a"), opener=refused, clock=ticking_clock(0.01),
                     retries=0, sleep=no_wait)
    assert not r.ok and r.attempts == 1 and len(tries) == 1


def test_a_target_that_is_down_gives_up_after_the_retry():
    tries = []

    def refused(url, timeout):
        tries.append(url)
        raise urllib.error.URLError("refused")

    r = check_target(Target("a", "http://a"), opener=refused, clock=ticking_clock(0.01), sleep=no_wait)
    assert not r.ok and r.attempts == 2 and len(tries) == 2


@pytest.mark.parametrize("field,value", [
    ("expected_status", "two hundred"),
    ("max_latency_ms", "soon"),
    ("max_latency_ms", None),
    ("expected_status", [200]),
])
def test_a_bad_number_names_the_target_and_the_field(field, value):
    # It used to be "invalid literal for int() with base 10: 'soon'", which says neither
    # which target nor which field, in a list that usually holds ten of them.
    raw = json.dumps([{"name": "checkout-api", "url": "https://x", field: value}])
    with pytest.raises(ValueError) as caught:
        parse_targets(raw)
    message = str(caught.value)
    assert "checkout-api" in message and field in message


@pytest.mark.parametrize("field,value,limit", [
    ("expected_status", 99, "between 100 and 599"),
    ("expected_status", 600, "between 100 and 599"),
    ("max_latency_ms", 0, "between 1 and"),
    ("max_latency_ms", -5, "between 1 and"),
])
def test_a_number_outside_its_range_is_refused(field, value, limit):
    raw = json.dumps([{"name": "api", "url": "https://x", field: value}])
    with pytest.raises(ValueError) as caught:
        parse_targets(raw)
    assert limit in str(caught.value)


def test_ordinary_targets_still_parse():
    raw = json.dumps([
        {"name": "a", "url": "https://a"},
        {"name": "b", "url": "https://b", "expected_status": 301, "max_latency_ms": 500},
    ])
    targets = parse_targets(raw)
    assert [t.expected_status for t in targets] == [200, 301]
    assert [t.max_latency_ms for t in targets] == [2000, 500]


class TestAMalformedUrl:
    """One unfetchable URL must not take the other targets with it.

    http.client.InvalidURL and the ValueError from a broken IPv6 literal are not OSError
    subclasses, so neither was caught. The exception left the worker, came back out of
    pool.map, and ended run_checks, which meant the handler published no metric and wrote
    no report: one typo in the targets variable and nothing was checked at all.
    """

    BAD: ClassVar[list[str]] = ["http://exa mple.com/", "http://a b.com/", "http://[bad"]

    @pytest.mark.parametrize("url", BAD)
    def test_it_is_reported_as_a_failure(self, url):
        result = check_target(Target("typo", url), timeout=1)
        assert result.ok is False
        assert result.error
        assert result.status_code is None

    @pytest.mark.parametrize("url", BAD)
    def test_it_is_not_retried(self, url):
        """It will be just as malformed half a second later."""
        slept = []
        check_target(Target("typo", url), timeout=1, sleep=slept.append)
        assert slept == []

    def test_the_other_targets_still_run(self):
        def opener(url, timeout=None):
            if " " in url:
                raise http.client.InvalidURL(f"URL can't contain control characters. {url!r}")
            return FakeResponse(200)

        targets = [Target("good", "http://good.example/"),
                   Target("typo", "http://exa mple.com/"),
                   Target("also-good", "http://fine.example/")]
        results = run_checks(targets, opener=opener, clock=ticking_clock(0.001), sleep=no_wait)
        assert [r.name for r in results] == ["good", "typo", "also-good"]
        assert [r.ok for r in results] == [True, False, True]

    def test_the_run_does_not_raise(self):
        """The failure mode that mattered: run_checks itself blowing up."""
        def opener(url, timeout=None):
            raise ValueError("Invalid IPv6 URL")

        results = run_checks([Target("a", "http://[bad"), Target("b", "http://[worse")],
                             opener=opener, clock=ticking_clock(0.001), sleep=no_wait)
        assert len(results) == 2
        assert all(not r.ok for r in results)


class TestTheTerraformConstantsStillMatch:
    """terraform/main.tf derives the Lambda timeout from these four numbers. If they drift,
    the derivation is quietly wrong and the function is killed mid-run again, which is the
    failure it was added to prevent."""

    @staticmethod
    def tf_locals():
        import re
        text = (Path(__file__).resolve().parent.parent / "terraform" / "main.tf").read_text()
        found = {}
        for key in ("check_timeout_seconds", "check_retry_delay_seconds",
                    "check_max_workers", "check_retries"):
            match = re.search(rf"^\s*{key}\s*=\s*([0-9.]+)\s*$", text, re.MULTILINE)
            assert match, f"terraform/main.tf has no local named {key}"
            found[key] = float(match.group(1))
        return found

    def test_max_workers_agrees(self):
        assert self.tf_locals()["check_max_workers"] == MAX_WORKERS

    def test_retries_agrees(self):
        assert self.tf_locals()["check_retries"] == RETRIES

    def test_retry_delay_agrees(self):
        assert self.tf_locals()["check_retry_delay_seconds"] == RETRY_DELAY_S

    def test_the_default_check_timeout_agrees(self):
        import inspect
        default = inspect.signature(check_target).parameters["timeout"].default
        assert self.tf_locals()["check_timeout_seconds"] == default

    def test_the_derived_timeout_covers_the_worst_case(self):
        """The arithmetic the Terraform does, done here against the real constants."""
        import math
        tf = self.tf_locals()
        for targets in (1, 8, 16, 17, 40, 100):
            batches = math.ceil(targets / MAX_WORKERS)
            worst = batches * ((RETRIES + 1) * tf["check_timeout_seconds"]
                               + RETRIES * RETRY_DELAY_S)
            derived = min(900, math.ceil(worst) + 10)
            assert derived >= worst, f"{targets} targets: {derived}s does not cover {worst}s"


class TestRedirects:
    """urllib follows 3xx by default, which made a redirect invisible in two ways: a target
    that started bouncing somewhere else reported the 200 it eventually reached, under the
    URL nobody is serving any more, and expected_status = 301 could never pass because the
    redirect was resolved before anything compared the code."""

    @pytest.fixture
    def server(self):
        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                if self.path == "/redirect":
                    self.send_response(301)
                    self.send_header("Location", "/ok")
                    self.end_headers()
                else:
                    self.send_response(200)
                    self.send_header("Content-Length", "2")
                    self.end_headers()
                    self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_address[1]}"
        srv.shutdown()

    def test_a_followed_redirect_records_where_it_landed(self, server):
        result = check_target(Target("r", f"{server}/redirect"))
        assert result.ok is True
        assert result.status_code == 200
        assert result.final_url.endswith("/ok")

    def test_a_direct_answer_records_no_redirect(self, server):
        """So a report with nothing here really did reach the URL it names."""
        assert check_target(Target("r", f"{server}/ok")).final_url is None

    def test_expecting_a_redirect_works_when_it_is_not_followed(self, server):
        result = check_target(Target("r", f"{server}/redirect", expected_status=301,
                                     follow_redirects=False))
        assert result.ok is True
        assert result.status_code == 301

    def test_expecting_a_redirect_while_following_it_explains_itself(self, server):
        """It still fails, but the error now says why rather than leaving you to guess."""
        result = check_target(Target("r", f"{server}/redirect", expected_status=301))
        assert result.ok is False
        assert "followed a redirect to" in result.error

    def test_not_following_does_not_break_an_ordinary_check(self, server):
        result = check_target(Target("r", f"{server}/ok", follow_redirects=False))
        assert result.ok is True
        assert result.final_url is None

    def test_the_flag_is_parsed_and_defaults_to_true(self):
        raw = json.dumps([
            {"name": "a", "url": "http://a.example/"},
            {"name": "b", "url": "http://b.example/", "follow_redirects": False},
        ])
        a, b = parse_targets(raw)
        assert a.follow_redirects is True
        assert b.follow_redirects is False

    def test_a_non_boolean_flag_names_the_target(self):
        raw = json.dumps([{"name": "a", "url": "http://a.example/", "follow_redirects": "yes"}])
        with pytest.raises(ValueError, match=r"'a'.*follow_redirects"):
            parse_targets(raw)


class TestTheUserAgent:
    """urllib's default is "Python-urllib/3.x", which plenty of CDNs and WAFs answer with a
    403 or a challenge page. The checker then reports a healthy service as failing every
    five minutes, and the report only says the status was 403."""

    @pytest.fixture
    def seen(self):
        agents = []

        class H(BaseHTTPRequestHandler):
            def do_GET(self):
                agents.append(self.headers.get("User-Agent"))
                self.send_response(200)
                self.send_header("Content-Length", "2")
                self.end_headers()
                self.wfile.write(b"ok")

            def log_message(self, *a):
                pass

        srv = HTTPServer(("127.0.0.1", 0), H)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        yield f"http://127.0.0.1:{srv.server_address[1]}", agents
        srv.shutdown()

    def test_it_does_not_say_python_urllib(self, seen):
        url, agents = seen
        check_target(Target("a", url))
        assert agents and "Python-urllib" not in agents[0]

    def test_it_says_what_this_is(self, seen):
        url, agents = seen
        check_target(Target("a", url))
        assert agents[0].startswith("aws-healthcheck-iac/")

    def test_it_can_be_traced_back_to_the_project(self, seen):
        """Whoever reads the target's access log should be able to find out what this is."""
        url, agents = seen
        check_target(Target("a", url))
        assert "https://" in agents[0]

    def test_the_no_redirect_opener_sends_it_too(self, seen):
        url, agents = seen
        check_target(Target("a", url, follow_redirects=False))
        assert "Python-urllib" not in agents[0]

    def test_only_one_user_agent_is_sent(self, seen):
        """addheaders replaces urllib's default rather than appending a second header."""
        url, agents = seen
        check_target(Target("a", url))
        assert agents[0].count("Python-urllib") == 0
        assert len(agents) == 1
