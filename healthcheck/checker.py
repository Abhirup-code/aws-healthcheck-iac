"""Core health-check logic. Standard library only, so it runs anywhere."""
from __future__ import annotations

import http.client
import json
import time
import urllib.error
import urllib.request
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, dataclass
from typing import Callable, Iterable, Optional

# Checks are network waits, so they overlap well even on a 128 MB Lambda. Eight at a time is
# enough to keep the worst case inside the function timeout for any sensible target list,
# without opening so many sockets that the targets see the checker as a burst of traffic.
MAX_WORKERS = 8

# One retry for a connection that never completed, and a short pause before it. A dropped
# packet is not an outage, and the alarm fires on a single bad run.
RETRIES = 1
RETRY_DELAY_S = 0.5

# urllib sends "Python-urllib/3.x", which a good many CDNs and WAFs answer with 403 or a
# challenge page on sight. The checker then reports a perfectly healthy service as failing,
# every five minutes, and the only way to find out why is to read the report and notice the
# status is 403 rather than the 200 the site gives a browser. Saying what this is also gives
# whoever reads the target's access log something better than an anonymous robot hitting one
# URL at a fixed interval.
USER_AGENT = "aws-healthcheck-iac/1.0 (+https://github.com/Abhirup-code/aws-healthcheck-iac)"


@dataclass
class Target:
    name: str
    url: str
    expected_status: int = 200
    max_latency_ms: int = 2000
    # Whether to follow 3xx. urllib follows by default, which makes a redirect invisible: a
    # target that now bounces to a login page or a parked domain reports the 200 it reached,
    # under the URL you asked for. It also makes expected_status = 301 impossible to satisfy,
    # because the redirect is resolved before anything compares the code.
    follow_redirects: bool = True


@dataclass
class CheckResult:
    name: str
    url: str
    ok: bool
    status_code: Optional[int]
    latency_ms: Optional[int]
    error: Optional[str]
    attempts: int = 1
    # Where the check actually ended up, when that is not where it started. None means no
    # redirect was followed, so a report that says nothing here really did reach the URL named.
    final_url: Optional[str] = None


def parse_targets(raw: str) -> list[Target]:
    """Parse a JSON list of targets. Raises ValueError on bad input."""
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        raise ValueError(f"targets is not valid JSON: {exc}") from exc
    if not isinstance(items, list) or not items:
        raise ValueError("targets must be a non-empty JSON list")
    targets = []
    for i, item in enumerate(items):
        if not isinstance(item, dict) or "name" not in item or "url" not in item:
            raise ValueError(f"target {i} needs 'name' and 'url'")
        if not str(item["url"]).startswith(("http://", "https://")):
            raise ValueError(f"target {item['name']!r} url must start with http:// or https://")
        name = str(item["name"])
        targets.append(
            Target(
                name=name,
                url=str(item["url"]),
                expected_status=_whole(item, "expected_status", 200, name, 100, 599),
                max_latency_ms=_whole(item, "max_latency_ms", 2000, name, 1, 24 * 60 * 60 * 1000),
                follow_redirects=_flag(item, "follow_redirects", True, name),
            )
        )
    return targets


def _whole(item: dict, key: str, default: int, name: str, low: int, high: int) -> int:
    """One optional whole number from a target, or a ValueError that says which one.

    int() raised its own message on anything unparseable, so a typo in one target produced
    "invalid literal for int() with base 10: 'soon'" and left the reader to work out which
    target, which field, and which of the two numbers it meant. These values come from a
    Terraform variable, so the reader is usually looking at a list of ten of them.
    """
    value = item.get(key, default)
    try:
        number = int(value)
    except (TypeError, ValueError):
        raise ValueError(f"target {name!r}: {key} must be a whole number, not {value!r}") from None
    if not low <= number <= high:
        raise ValueError(f"target {name!r}: {key} must be between {low} and {high}, not {number}")
    return number


def _flag(item: dict, key: str, default: bool, name: str) -> bool:
    """One optional true/false from a target, or a ValueError that says which one."""
    value = item.get(key, default)
    if isinstance(value, bool):
        return value
    raise ValueError(f"target {name!r}: {key} must be true or false, not {value!r}")


class _NoRedirects(urllib.request.HTTPRedirectHandler):
    """Hands the 3xx back instead of chasing it."""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _opener_for(target: Target) -> Callable:
    opener = (urllib.request.build_opener() if target.follow_redirects
              else urllib.request.build_opener(_NoRedirects))
    # addheaders replaces urllib's default User-Agent rather than adding a second one.
    opener.addheaders = [("User-Agent", USER_AGENT)]
    return opener.open


def check_target(
    target: Target,
    timeout: float = 5.0,
    opener: Optional[Callable] = None,
    clock: Callable[[], float] = time.monotonic,
    retries: int = RETRIES,
    sleep: Callable[[float], None] = time.sleep,
) -> CheckResult:
    """Check one URL. A target passes if the status matches and it is fast enough.

    A connection that never completed is tried once more. The alarm fires on a single bad
    run, so one dropped packet used to page somebody about a service that was healthy again
    before the phone stopped buzzing. Only connection-level failures are retried: a wrong
    status code and a slow response are answers from the server, and asking a second time
    would hide them.
    """
    fetch = opener or _opener_for(target)
    attempts = 0
    while True:
        attempts += 1
        start = clock()
        status: Optional[int] = None
        error: Optional[str] = None
        landed: Optional[str] = None
        fatal = False
        try:
            with fetch(target.url, timeout=timeout) as resp:
                status = resp.status
                # Where the response actually came from. urllib follows redirects by
                # default, so without this a target that started bouncing to a login page
                # reported a healthy 200 under the URL nobody is serving any more.
                reached = getattr(resp, "url", None) or getattr(resp, "geturl", lambda: None)()
                if reached and reached != target.url:
                    landed = reached
        except urllib.error.HTTPError as exc:
            status = exc.code
        except (urllib.error.URLError, TimeoutError, OSError) as exc:
            error = f"{type(exc).__name__}: {getattr(exc, 'reason', exc)}"
        except (http.client.HTTPException, ValueError) as exc:
            # A URL urllib will not even attempt. A space in the host raises
            # http.client.InvalidURL and a broken IPv6 literal raises ValueError, and neither
            # is an OSError, so neither was caught: the exception came out of the worker,
            # through pool.map, and ended the whole run. One typo in one entry of the targets
            # variable meant every other target went unchecked and no report was written.
            # Not retried, because the URL will be just as malformed half a second later.
            error = f"{type(exc).__name__}: {exc}"
            fatal = True
        latency = int((clock() - start) * 1000)
        if error is None or fatal or attempts > retries:
            break
        sleep(RETRY_DELAY_S)

    ok = error is None and status == target.expected_status
    if error is None and status != target.expected_status:
        error = f"expected status {target.expected_status}, got {status}"
        if landed:
            error += f" (followed a redirect to {landed})"
    elif ok and latency > target.max_latency_ms:
        ok = False
        error = f"too slow: {latency} ms (limit {target.max_latency_ms} ms)"
    return CheckResult(target.name, target.url, ok, status, latency, error, attempts, landed)


def run_checks(targets: Iterable[Target], max_workers: int = MAX_WORKERS, **kwargs) -> list[CheckResult]:
    """Check every target, overlapping the waiting. Results keep the order of the input.

    These ran one after another, so the worst case was the number of targets times the
    timeout. Seven unreachable targets at the default five second timeout took 35 seconds
    against a Lambda configured for 30, and a function killed by its timeout publishes no
    metric and writes no report: the one run that had the most to say said nothing at all.
    """
    targets = list(targets)
    if len(targets) < 2:
        return [check_target(t, **kwargs) for t in targets]
    with ThreadPoolExecutor(max_workers=min(max_workers, len(targets))) as pool:
        return list(pool.map(lambda t: check_target(t, **kwargs), targets))


def summarize(results: list[CheckResult]) -> dict:
    failed = [r for r in results if not r.ok]
    return {
        "total": len(results),
        "failed": len(failed),
        "passed": len(results) - len(failed),
        "results": [asdict(r) for r in results],
    }


def build_alert_text(results: list[CheckResult]) -> Optional[str]:
    """Plain-text alert body, or None when everything passed."""
    failed = [r for r in results if not r.ok]
    if not failed:
        return None
    lines = [f"{len(failed)} of {len(results)} health checks failed:"]
    for r in failed:
        lines.append(f"- {r.name} ({r.url}): {r.error}")
    return "\n".join(lines)
