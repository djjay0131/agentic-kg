"""The broker HTTP surface (ADR-0014): auth, caps and usage."""

from __future__ import annotations

import pytest
from agentic_kg.agents.experiment_broker import (
    BrokerService,
    FakeProvider,
    InMemoryLedger,
    mint_run_token,
)
from agentic_kg_api.broker_app import app
from agentic_kg_api.routers import experiment_broker
from fastapi.testclient import TestClient

SECRET = "api-broker-secret"
MODEL = "gpt-6.2-sol"
EMBED = "text-embedding-3-small"
CALLER = "agentic-kg-experiment-staging@example.test"


def _token(*, caps=None, run_id="run-api", ttl=600, now=None):
    return mint_run_token(
        run_id=run_id,
        experiment_id="exp-api",
        tier=1,
        models=[MODEL, EMBED],
        datasets=[],
        caps=caps
        or {
            "max_requests": 5,
            "max_input_tokens": 10_000,
            "max_output_tokens": 10_000,
            "max_usd": 1.0,
            "wall_clock_seconds": 600,
        },
        secret=SECRET,
        now=now,
        ttl_seconds=ttl,
    )


@pytest.fixture
def broker():
    service = BrokerService(
        secret=SECRET,
        provider=FakeProvider(reply="ok", input_tokens=10, output_tokens=4),
        ledger=InMemoryLedger(),
        caller_allowlist={CALLER},
    )
    app.dependency_overrides[experiment_broker.get_broker_service] = lambda: service
    app.dependency_overrides[experiment_broker.require_broker_caller] = lambda: CALLER
    try:
        yield service
    finally:
        app.dependency_overrides.pop(experiment_broker.get_broker_service, None)
        app.dependency_overrides.pop(experiment_broker.require_broker_caller, None)


@pytest.fixture
def client():
    # No context manager: the broker lifespan only resets the singleton; the
    # tests override the service, so no Neo4j or provider is reached.
    yield TestClient(app)


def _headers(token: str) -> dict[str, str]:
    return {"X-Experiment-Run-Token": token}


def test_chat_and_embed_and_usage(client, broker):
    token = _token()
    chat = client.post(
        "/internal/experiments/broker/chat",
        headers=_headers(token),
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert chat.status_code == 200, chat.text
    assert chat.json()["content"] == "ok"
    embed = client.post(
        "/internal/experiments/broker/embed",
        headers=_headers(token),
        json={"model": EMBED, "input": ["a"]},
    )
    assert embed.status_code == 200, embed.text
    usage = client.get(
        "/internal/experiments/broker/usage/run-api", headers=_headers(token)
    )
    assert usage.status_code == 200, usage.text
    assert usage.json()["requests"] == 2


def test_over_cap_call_returns_429(client, broker):
    token = _token(caps={"max_requests": 1})
    first = client.post(
        "/internal/experiments/broker/chat",
        headers=_headers(token),
        json={"model": MODEL, "messages": [{"role": "user", "content": "one"}]},
    )
    assert first.status_code == 200
    second = client.post(
        "/internal/experiments/broker/chat",
        headers=_headers(token),
        json={"model": MODEL, "messages": [{"role": "user", "content": "two"}]},
    )
    assert second.status_code == 429
    assert "cap_requests" in second.json()["detail"]


@pytest.mark.parametrize(
    ("path", "payload"),
    [
        (
            "/internal/experiments/broker/chat",
            {"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
        ),
        (
            "/internal/experiments/broker/embed",
            {"model": EMBED, "input": ["a"]},
        ),
    ],
)
def test_unexpected_error_returns_json_detail_and_redacts_secret(
    client, broker, caplog, monkeypatch, path, payload
):
    secret = "sk-live-super-secret-key"

    class _ExplodingLedger(InMemoryLedger):
        def settle(self, run_id, **kwargs):
            raise RuntimeError(
                f"cost accounting failed with {secret} " + ("x" * 500)
            )

    monkeypatch.setenv("OPENAI_API_KEY", secret)
    service = BrokerService(
        secret=SECRET,
        provider=FakeProvider(reply="ok", input_tokens=10, output_tokens=4),
        ledger=_ExplodingLedger(),
        caller_allowlist={CALLER},
    )
    app.dependency_overrides[experiment_broker.get_broker_service] = lambda: service
    try:
        with caplog.at_level(
            "ERROR", logger="agentic_kg_api.routers.experiment_broker"
        ):
            response = client.post(path, headers=_headers(_token()), json=payload)
    finally:
        app.dependency_overrides[experiment_broker.get_broker_service] = (
            lambda: broker
        )

    assert response.status_code == 500
    detail = response.json()["detail"]
    assert detail.startswith("broker_internal_error: RuntimeError: ")
    assert "cost accounting failed" in detail
    assert secret not in detail
    assert "[redacted]" in detail
    assert len(detail) <= 300
    assert any(
        record.exc_info
        for record in caplog.records
        if record.name == "agentic_kg_api.routers.experiment_broker"
    )


def test_wrong_caller_returns_401(client, broker):
    app.dependency_overrides[experiment_broker.require_broker_caller] = (
        lambda: "intruder@example.test"
    )
    try:
        response = client.post(
            "/internal/experiments/broker/chat",
            headers=_headers(_token()),
            json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
        )
    finally:
        app.dependency_overrides[experiment_broker.require_broker_caller] = (
            lambda: CALLER
        )
    assert response.status_code == 401
    assert "caller_not_allowed" in response.json()["detail"]


def test_expired_token_returns_401(client, broker):
    import time

    token = _token(ttl=10, now=int(time.time()) - 100)
    response = client.post(
        "/internal/experiments/broker/chat",
        headers=_headers(token),
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 401
    assert "token_expired" in response.json()["detail"]


def test_missing_run_token_returns_401(client, broker):
    response = client.post(
        "/internal/experiments/broker/chat",
        json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
    )
    assert response.status_code == 401


def test_usage_rejects_a_token_for_another_run(client, broker):
    token = _token(run_id="run-other")
    response = client.get(
        "/internal/experiments/broker/usage/run-api", headers=_headers(token)
    )
    assert response.status_code == 404


def test_unconfigured_broker_returns_503(client, broker):
    app.dependency_overrides[experiment_broker.get_broker_service] = lambda: None
    try:
        response = client.post(
            "/internal/experiments/broker/chat",
            headers=_headers(_token()),
            json={"model": MODEL, "messages": [{"role": "user", "content": "hi"}]},
        )
    finally:
        app.dependency_overrides[experiment_broker.get_broker_service] = (
            lambda: broker
        )
    assert response.status_code == 503


def test_unverified_caller_header_is_dev_only(monkeypatch):
    from fastapi import HTTPException

    monkeypatch.setenv("AUTH_MODE", "dev")
    monkeypatch.setenv("EXPERIMENT_BROKER_ALLOW_UNVERIFIED_CALLER", "true")
    caller = experiment_broker.require_broker_caller(
        request=None, x_broker_caller=CALLER, authorization=None
    )
    assert caller == CALLER

    # In IAP mode the escape hatch is refused, so the same call needs a token.
    monkeypatch.setenv("AUTH_MODE", "iap")
    with pytest.raises(HTTPException) as exc:
        experiment_broker.require_broker_caller(
            request=None, x_broker_caller=CALLER, authorization=None
        )
    assert exc.value.status_code == 401
