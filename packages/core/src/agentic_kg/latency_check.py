"""Warm-path latency probe for the private staging API.

Why this runs in the Cloud Run Job
----------------------------------
ADR-0012 makes the API private: the browser only talks to the UI, and the UI
proxies to the API with a Cloud Run ID token. A GitHub runner cannot call the
API without an ID token, but the ingest Job's runtime identity already has
``roles/run.invoker`` (the same identity ``check_api_key`` uses). Running here
also means the probe shares the Job image, network and secrets with the real
workers, exactly like ``llm-check`` and ``sandbox-check``.

What it measures
----------------
1. **Cold-start TTFB**: the first request to ``/health`` after the Job starts,
   reported but never gating. ``/health`` is the lightweight liveness endpoint
   and does not touch Neo4j.
2. **Warm read latency**: ``requests`` timed GETs to each main read endpoint
   (stats, problems list, workflows list, graph). The median and p95 per
   endpoint and overall are printed and, only the overall/endpoint p95 above
   ``threshold_ms`` fails the deploy, so a real regression such as the
   "15-25 s workflow list" cannot ship. Cold start is reported, not gated.

The UI is behind IAP. A service account is not an IAP end user, so the UI TTFB
is measured by the post-deploy Playwright job (which mints a short-lived IAP
JWT) and reported there; this probe says that plainly instead of pretending the
UI was reachable.
"""

from __future__ import annotations

import json
import math
import time
import urllib.request
from collections.abc import Callable, Iterable
from typing import Any
from urllib.parse import quote

#: Main read endpoints a first visit hits. Kept as route paths, not full URLs.
DEFAULT_ENDPOINTS: tuple[str, ...] = (
    "/api/stats",
    "/api/problems",
    "/api/agents/workflows",
    "/api/graph",
)
DEFAULT_THRESHOLD_MS = 2000.0
DEFAULT_REQUESTS = 20
DEFAULT_TIMEOUT = 30.0
READY_PATH = "/ready"
HEALTH_PATH = "/health"

METADATA_IDENTITY_URL = (
    "http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/default/identity"
)


def _urlopen(request: urllib.request.Request, *, timeout: float):
    return urllib.request.urlopen(request, timeout=timeout)  # noqa: S310 - operator config


def metadata_identity_token(
    api_url: str, *, http: Callable[..., Any] = _urlopen
) -> str | None:
    """Return a Cloud Run ID token for ``api_url`` from the metadata server."""
    url = f"{METADATA_IDENTITY_URL}?audience={quote(api_url.rstrip('/'), safe='')}&format=full"
    request = urllib.request.Request(url, headers={"Metadata-Flavor": "Google"})
    try:
        with http(request, timeout=5) as response:
            token = response.read().decode("utf-8").strip()
        return token or None
    except Exception:  # noqa: BLE001 - not on GCP (local tests) is not fatal
        return None


def _percentile(values: list[float], pct: float) -> float | None:
    """Linear-interpolated percentile (matches numpy's default)."""
    if not values:
        return None
    ordered = sorted(values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (len(ordered) - 1) * (pct / 100.0)
    low = math.floor(rank)
    high = math.ceil(rank)
    if low == high:
        return ordered[int(rank)]
    weight = rank - low
    return ordered[low] * (1 - weight) + ordered[high] * weight


def _timed_get(
    url: str,
    *,
    timeout: float,
    identity_token: str | None,
    http: Callable[..., Any] = _urlopen,
) -> tuple[int, float, float]:
    """GET ``url`` and return ``(status, ttfb_ms, duration_ms)``.

    TTFB is the time until the response headers arrive (``urlopen`` returns);
    duration includes reading the body. Both are wall-clock measurements.
    """
    headers = {"Accept": "application/json"}
    if identity_token:
        headers["Authorization"] = f"Bearer {identity_token}"
    request = urllib.request.Request(url, headers=headers)
    start = time.perf_counter()
    with http(request, timeout=timeout) as response:
        ttfb_ms = (time.perf_counter() - start) * 1000.0
        status = getattr(response, "status", 0)
        response.read()
    duration_ms = (time.perf_counter() - start) * 1000.0
    return status, ttfb_ms, duration_ms


def _wait_ready(
    base_url: str,
    *,
    timeout: float,
    identity_token: str | None,
    http: Callable[..., Any],
    sleep: Callable[[float], None],
    interval: float = 2.0,
) -> bool:
    """Poll ``/ready`` until it returns 200 or ``timeout`` elapses."""
    deadline = time.perf_counter() + timeout
    while True:
        try:
            status, _, _ = _timed_get(
                f"{base_url}{READY_PATH}",
                timeout=min(10.0, timeout),
                identity_token=identity_token,
                http=http,
            )
            if status == 200:
                return True
        except Exception:  # noqa: BLE001 - not ready yet / transient
            pass
        if time.perf_counter() >= deadline:
            return False
        sleep(interval)


def probe_latency(
    base_url: str,
    *,
    endpoints: Iterable[str] = DEFAULT_ENDPOINTS,
    requests: int = DEFAULT_REQUESTS,
    threshold_ms: float = DEFAULT_THRESHOLD_MS,
    timeout: float = DEFAULT_TIMEOUT,
    ready_timeout: float = 120.0,
    identity_token: str | None = None,
    http: Callable[..., Any] = _urlopen,
    sleep: Callable[[float], None] = time.sleep,
) -> dict[str, Any]:
    """Measure cold-start TTFB and warm read latency; return a report dict."""
    base = base_url.rstrip("/")
    report: dict[str, Any] = {
        "api_url": base,
        "threshold_ms": threshold_ms,
        "cold_start_ttfb_ms": None,
        "ready": False,
        "endpoints": {},
        "overall": {"count": 0, "median_ms": None, "p95_ms": None},
        "warm_p95_ok": False,
    }

    # 1. First request: cold-start time-to-first-byte. Reported, not gating.
    try:
        status, ttfb_ms, duration_ms = _timed_get(
            f"{base}{HEALTH_PATH}",
            timeout=timeout,
            identity_token=identity_token,
            http=http,
        )
        report["cold_start_ttfb_ms"] = round(ttfb_ms, 1)
        report["cold_start_status"] = status
        report["cold_start_duration_ms"] = round(duration_ms, 1)
    except Exception as exc:  # noqa: BLE001 - reported, never gates
        report["cold_start_error"] = f"{type(exc).__name__}: {exc}"

    # 2. Wait for the deep readiness check before measuring warm latency, so a
    #    still-initialising instance is not measured as "warm".
    report["ready"] = _wait_ready(
        base,
        timeout=ready_timeout,
        identity_token=identity_token,
        http=http,
        sleep=sleep,
    )

    # 3. Warm read endpoints.
    all_durations: list[float] = []
    for path in endpoints:
        durations: list[float] = []
        statuses: dict[str, int] = {}
        errors: list[str] = []
        for attempt in range(requests):
            try:
                status, _, duration_ms = _timed_get(
                    f"{base}{path}",
                    timeout=timeout,
                    identity_token=identity_token,
                    http=http,
                )
                statuses[str(status)] = statuses.get(str(status), 0) + 1
                durations.append(duration_ms)
                all_durations.append(duration_ms)
            except Exception as exc:  # noqa: BLE001 - counted, not fatal
                errors.append(f"{type(exc).__name__}: {exc}")
            if attempt == 0 and statuses.get("503"):
                # The runner may still be building; give it a moment, then
                # continue. This only affects status, not the latency gate.
                sleep(1.0)
        report["endpoints"][path] = {
            "count": len(durations),
            "median_ms": round(_percentile(durations, 50), 1) if durations else None,
            "p95_ms": round(_percentile(durations, 95), 1) if durations else None,
            "min_ms": round(min(durations), 1) if durations else None,
            "max_ms": round(max(durations), 1) if durations else None,
            "status_counts": statuses,
            "error_count": len(errors),
            "error_sample": errors[0] if errors else None,
        }

    overall_median = _percentile(all_durations, 50)
    overall_p95 = _percentile(all_durations, 95)
    report["overall"] = {
        "count": len(all_durations),
        "median_ms": round(overall_median, 1) if overall_median is not None else None,
        "p95_ms": round(overall_p95, 1) if overall_p95 is not None else None,
    }

    endpoint_p95 = [
        value["p95_ms"]
        for value in report["endpoints"].values()
        if value["p95_ms"] is not None
    ]
    worst = max(endpoint_p95) if endpoint_p95 else None
    report["overall"]["worst_endpoint_p95_ms"] = worst
    report["warm_p95_ok"] = bool(
        overall_p95 is not None
        and overall_p95 <= threshold_ms
        and (worst is None or worst <= threshold_ms)
    )
    return report


def format_table(report: dict[str, Any]) -> str:
    """Render the report as a compact table plus a cold-start line."""
    lines = [
        f"API: {report['api_url']}",
        f"Cold-start TTFB (/health): {report.get('cold_start_ttfb_ms')} ms"
        f" (status {report.get('cold_start_status', 'n/a')}) — reported, not gating",
        f"Ready (/ready): {'yes' if report.get('ready') else 'no (timed out)'}",
        "",
        "| route | n | median ms | p95 ms | max ms | status |",
        "|---|---:|---:|---:|---:|---|",
    ]
    for path, stats in report["endpoints"].items():
        statuses = ", ".join(f"{k}:{v}" for k, v in sorted(stats["status_counts"].items()))
        if not statuses:
            statuses = f"errors:{stats['error_count']}"
        lines.append(
            f"| `{path}` | {stats['count']} | {stats['median_ms']} | "
            f"{stats['p95_ms']} | {stats['max_ms']} | {statuses} |"
        )
    overall = report["overall"]
    lines.append(
        f"| **overall** | {overall['count']} | {overall['median_ms']} | "
        f"{overall['p95_ms']} | | |"
    )
    lines.append("")
    verdict = "PASS" if report["warm_p95_ok"] else "FAIL"
    lines.append(
        f"Warm p95 gate (<= {report['threshold_ms']:.0f} ms; worst endpoint "
        f"{overall.get('worst_endpoint_p95_ms')} ms): {verdict}"
    )
    return "\n".join(lines)


def markdown_table(report: dict[str, Any]) -> str:
    """A GitHub-job-summary flavoured view of the report."""
    return (
        "## Staging API latency check\n\n"
        + format_table(report)
        + "\n"
    )


def main(
    *,
    api_url: str,
    endpoints: Iterable[str] = DEFAULT_ENDPOINTS,
    requests: int = DEFAULT_REQUESTS,
    threshold_ms: float = DEFAULT_THRESHOLD_MS,
    timeout: float = DEFAULT_TIMEOUT,
    ready_timeout: float = 120.0,
    identity_token: str | None = None,
    as_json: bool = False,
    as_markdown: bool = False,
) -> int:
    """Run the probe, print the report, and return an exit code (0 = ok)."""
    token = identity_token or metadata_identity_token(api_url)
    report = probe_latency(
        api_url,
        endpoints=endpoints,
        requests=requests,
        threshold_ms=threshold_ms,
        timeout=timeout,
        ready_timeout=ready_timeout,
        identity_token=token,
    )
    if as_json:
        print(json.dumps(report, indent=2, sort_keys=True))
    if as_markdown:
        print(markdown_table(report))
    if not as_json and not as_markdown:
        print(format_table(report))
    return 0 if report["warm_p95_ok"] else 1


__all__ = [
    "DEFAULT_ENDPOINTS",
    "DEFAULT_REQUESTS",
    "DEFAULT_THRESHOLD_MS",
    "format_table",
    "main",
    "markdown_table",
    "metadata_identity_token",
    "probe_latency",
]
