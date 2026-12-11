"""The deploy probe and the production broker must agree on route and host.

The 2026-12-09 staging deploy reported ``Tier 1 chat probe failed (404)`` with
an HTML body. That body is the Google Frontend's "Page not found", so the
request never reached a container; the route/prefix and the broker entrypoint
were not the problem. These tests make that separation explicit so a *route*
regression is caught here and a *network* regression cannot masquerade as one:

* build the broker app exactly the way Terraform starts it in production
  (``args = ["agentic_kg_api.broker_app:app", ...]``) and prove the probe's own
  chat path answers with a stubbed upstream (never 404);
* prove every path the probe builds is a route on that production app.
"""

from __future__ import annotations

import importlib
import re
from pathlib import Path
from typing import Any

import pytest
from agentic_kg.agents.config import SandboxConfig
from agentic_kg.agents.experiment_broker import (
    BrokerService,
    FakeProvider,
    InMemoryLedger,
    mint_run_token,
)
from agentic_kg.agents.sandbox import run_tier1_check
from agentic_kg_api.routers import experiment_broker
from fastapi import FastAPI
from fastapi.testclient import TestClient

_REPO_ROOT = Path(__file__).resolve().parents[3]
_MAIN_TF = _REPO_ROOT / "infra" / "main.tf"

SECRET = "route-contract-secret"
MODEL = "gpt-6.2-sol"
EMBED = "text-embedding-3-small"
CALLER = "agentic-kg-experiment-staging@example.test"
BROKER_BASE = "https://broker.example"


def _production_broker_module() -> str:
    """The module the broker Cloud Run service is started with in Terraform."""
    block = _MAIN_TF.read_text(encoding="utf-8").split(
        'resource "google_cloud_run_v2_service" "experiment_broker"', 1
    )[1]
    block = block.split('\nresource "', 1)[0]
    match = re.search(r'args\s*=\s*\["([^"]+)"', block)
    assert match, "experiment_broker has no `args = [\"<module>:<attr>\"...]`"
    return match.group(1)


def _production_broker_app() -> FastAPI:
    module_path, attr = _production_broker_module().split(":", 1)
    return getattr(importlib.import_module(module_path), attr)


def _token() -> str:
    return mint_run_token(
        run_id="run-route",
        experiment_id="exp-route",
        tier=1,
        models=[MODEL, EMBED],
        datasets=[],
        caps={
            "max_requests": 5,
            "max_input_tokens": 10_000,
            "max_output_tokens": 10_000,
            "max_usd": 1.0,
            "wall_clock_seconds": 600,
        },
        secret=SECRET,
    )


class _Response:
    def __init__(self, status_code: int, payload: dict | None = None) -> None:
        self.status_code = status_code
        self._payload = payload or {}
        self.text = str(self._payload)

    def json(self) -> dict:
        return self._payload


class _CapturingHttp:
    """2 calls succeed, the 3rd is capped; records every URL the probe builds."""

    def __init__(self) -> None:
        self.urls: list[str] = []

    def post(self, url: str, *, headers: Any, json: Any, timeout: float) -> _Response:
        self.urls.append(url)
        if len(self.urls) <= 2:
            return _Response(200, {"run": {"requests": len(self.urls)}})
        return _Response(429, {"detail": "cap_requests: cap reached"})


def _probe_paths() -> list[str]:
    config = SandboxConfig()
    config.broker_url = BROKER_BASE
    config.broker_token_secret = SECRET
    config.allowed_models = [MODEL, EMBED]
    http = _CapturingHttp()
    report = run_tier1_check(config, http=http)
    # Sanity: the probe's own logic succeeded against the fake, so the captured
    # URLs are the paths it actually calls.
    assert report.ok is True, report.message
    base = BROKER_BASE.rstrip("/")
    return [url[len(base) :] for url in http.urls]


@pytest.fixture
def standing_broker():
    app = _production_broker_app()
    service = BrokerService(
        secret=SECRET,
        provider=FakeProvider(reply="ok", input_tokens=10, output_tokens=4),
        ledger=InMemoryLedger(),
        caller_allowlist={CALLER},
    )
    app.dependency_overrides[experiment_broker.get_broker_service] = lambda: service
    app.dependency_overrides[experiment_broker.require_broker_caller] = lambda: CALLER
    try:
        yield app
    finally:
        app.dependency_overrides.pop(experiment_broker.get_broker_service, None)
        app.dependency_overrides.pop(experiment_broker.require_broker_caller, None)


def test_probe_paths_are_routes_in_the_production_broker():
    # The OpenAPI paths are the routes the mounted app actually serves (the
    # router is included as a sub-router, so ``app.routes`` does not flatten).
    routes = set(_production_broker_app().openapi()["paths"])
    paths = _probe_paths()
    assert paths, "the probe built no broker URLs"
    for path in paths:
        assert path in routes, (
            f"probe called {path!r}, which the production broker app does not "
            f"serve; routes={sorted(routes)}"
        )


def test_production_broker_serves_the_probe_chat_route(standing_broker):
    client = TestClient(standing_broker)
    chat_path = next(path for path in _probe_paths() if path.endswith("/chat"))
    response = client.post(
        chat_path,
        headers={"X-Experiment-Run-Token": _token()},
        json={
            "model": MODEL,
            "messages": [{"role": "user", "content": "Reply with the single word ok."}],
            "max_tokens": 8,
        },
    )
    assert response.status_code != 404, (
        "the deploy probe's chat path is a 404 on the app Terraform starts; "
        f"path={chat_path}, body={response.text[:200]}"
    )
    assert response.status_code == 200, response.text
    assert response.json()["content"] == "ok"


def test_production_broker_health_route_exists(standing_broker):
    # The service URL the deploy prints is only useful if the app is alive.
    client = TestClient(standing_broker)
    assert client.get("/health").status_code == 200
