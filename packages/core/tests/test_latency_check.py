"""The deploy-time latency probe.

The probe runs in the staging Job because the API is private (ADR-0012), so its
correctness is pinned here with an in-process fake HTTP client: TTFB and warm
percentiles are measured, the cold-start value is reported but never gates, and
only a warm p95 over the threshold exits non-zero.
"""

from __future__ import annotations

import time

import pytest
from agentic_kg import latency_check
from agentic_kg.cli import build_parser
from agentic_kg.latency_check import (
    _percentile,
    format_table,
    metadata_identity_token,
    probe_latency,
)
from agentic_kg.latency_check import (
    main as latency_main,
)


class _FakeResponse:
    def __init__(self, status: int, body: bytes = b"{}") -> None:
        self.status = status
        self._body = body

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *_exc):
        return False


def _fake_http(status_by_path=None, delay: float = 0.0, raise_on=()):
    status_by_path = status_by_path or {}

    def _http(request, *, timeout):
        path = request.full_url.split("://", 1)[1]
        path = "/" + path.split("/", 1)[1] if "/" in path else "/"
        if any(fragment in request.full_url for fragment in raise_on):
            raise ConnectionError("boom")
        if delay:
            time.sleep(delay)
        return _FakeResponse(status_by_path.get(path, 200))

    return _http


class TestPercentile:
    def test_percentile_of_known_values(self):
        assert _percentile([], 50) is None
        assert _percentile([5.0], 95) == 5.0
        assert _percentile([10.0, 20.0, 30.0], 50) == 20.0
        # Linear interpolation: p95 of 1..20 sits just below the max.
        assert _percentile(list(map(float, range(1, 21))), 95) == pytest.approx(19.05)


class TestProbeLatency:
    def _probe(self, *, delay=0.0, threshold=1000.0, requests=5, raise_on=()):
        return probe_latency(
            "https://api.example",
            requests=requests,
            threshold_ms=threshold,
            identity_token="tok",
            http=_fake_http(delay=delay, raise_on=raise_on),
            sleep=lambda _s: None,
        )

    def test_collects_ttfb_and_warm_stats(self):
        report = self._probe()
        assert report["cold_start_ttfb_ms"] is not None
        assert report["cold_start_status"] == 200
        assert report["ready"] is True
        assert report["overall"]["count"] == 5 * len(latency_check.DEFAULT_ENDPOINTS)
        for path in latency_check.DEFAULT_ENDPOINTS:
            stats = report["endpoints"][path]
            assert stats["count"] == 5
            assert stats["status_counts"] == {"200": 5}
            assert stats["median_ms"] is not None
            assert stats["p95_ms"] is not None
        assert report["warm_p95_ok"] is True

    def test_slow_warm_p95_fails_the_gate(self):
        # 20 ms per request against a 1 ms threshold must fail; cold start is
        # unaffected by the gate.
        report = self._probe(delay=0.02, threshold=1.0)
        assert report["warm_p95_ok"] is False

    def test_transport_errors_are_counted_not_fatal(self):
        report = self._probe(raise_on=("/api/graph",))
        graph = report["endpoints"]["/api/graph"]
        assert graph["count"] == 0
        assert graph["error_count"] == 5
        assert graph["error_sample"].startswith("ConnectionError")

    def test_cold_start_error_is_reported_not_gating(self):
        report = self._probe(raise_on=("/health",))
        assert report["cold_start_ttfb_ms"] is None
        assert "cold_start_error" in report
        # Warm endpoints are unaffected, so with a generous threshold it passes.
        assert report["warm_p95_ok"] is True


class TestReportAndMain:
    def test_format_table_lists_routes_and_verdict(self):
        report = probe_latency(
            "https://api.example",
            requests=2,
            threshold_ms=1000.0,
            http=_fake_http(),
            sleep=lambda _s: None,
        )
        table = format_table(report)
        assert "/api/stats" in table
        assert "Cold-start TTFB" in table
        assert "PASS" in table

    def test_main_exit_zero_on_pass(self, monkeypatch):
        monkeypatch.setattr(
            latency_check,
            "probe_latency",
            lambda *a, **k: {
                "api_url": "https://api.example",
                "threshold_ms": 2000.0,
                "endpoints": {},
                "overall": {
                    "count": 4,
                    "median_ms": 10.0,
                    "p95_ms": 50.0,
                    "worst_endpoint_p95_ms": 50.0,
                },
                "warm_p95_ok": True,
            },
        )
        rc = latency_main(api_url="https://api.example", identity_token="tok")
        assert rc == 0

    def test_main_exit_nonzero_on_slow_p95(self, monkeypatch):
        monkeypatch.setattr(
            latency_check,
            "probe_latency",
            lambda *a, **k: {
                "api_url": "https://api.example",
                "threshold_ms": 2000.0,
                "endpoints": {},
                "overall": {
                    "count": 4,
                    "median_ms": 10.0,
                    "p95_ms": 25000.0,
                    "worst_endpoint_p95_ms": 25000.0,
                },
                "warm_p95_ok": False,
            },
        )
        rc = latency_main(api_url="https://api.example", identity_token="tok")
        assert rc == 1


class TestMetadataToken:
    def test_returns_none_without_metadata_server(self):
        def _boom(*_a, **_k):
            raise OSError("no metadata")

        assert metadata_identity_token("https://api.example", http=_boom) is None


class TestCliWiring:
    def test_latency_check_parses(self):
        parser = build_parser()
        args = parser.parse_args(
            ["latency-check", "--url", "https://api.example", "--threshold-ms", "1500"]
        )
        assert args.command == "latency-check"
        assert args.url == "https://api.example"
        assert args.threshold_ms == 1500.0
        assert args.requests == 20
