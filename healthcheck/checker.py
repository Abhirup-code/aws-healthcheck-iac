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


@dataclass
class Target:
    name: str
    url: str
    expected_status: int = 200
    max_latency_ms: int = 2000


@dataclass
class CheckResult:
    name: str
    url: str
    ok: bool
    status_code: Optional[int]
    latency_ms: Optional[int]
    error: Optional[str]
    attempts: int = 1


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


def check_target(
    target: Target,
    timeout: float = 5.0,
    opener: Callable = urllib.request.urlopen,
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
    attempts = 0
    while True:
        attempts += 1
        start = clock()
        status: Optional[int] = None
        error: Optional[str] = None
        fatal = False
        try:
            with opener(target.url, timeout=timeout) as resp:
                status = resp.status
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
    elif ok and latency > target.max_latency_ms:
        ok = False
        error = f"too slow: {latency} ms (limit {target.max_latency_ms} ms)"
    return CheckResult(target.name, target.url, ok, status, latency, error, attempts)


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
