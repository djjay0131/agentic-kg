"""Broker signing-key rotation is machine-generated and refuses placeholders."""

from __future__ import annotations

import pytest
from agentic_kg.agents.experiment_broker import TOKEN_SECRET_PLACEHOLDER
from agentic_kg.rotate_broker_token_gcp import rotate_broker_token


class _Store:
    def __init__(self) -> None:
        self.versions: list[tuple[str, str]] = []

    def add_version(self, secret_id: str, value: str) -> str:
        self.versions.append((secret_id, value))
        return f"{secret_id}/versions/{len(self.versions)}"


def test_rotation_generates_a_long_key():
    store = _Store()
    name = rotate_broker_token(store=store, secret_id="BROKER")
    assert store.versions
    secret_id, value = store.versions[0]
    assert secret_id == "BROKER"
    assert len(value) >= 32
    assert name.endswith("/1")


def test_rotation_refuses_the_public_placeholder():
    store = _Store()
    with pytest.raises(RuntimeError):
        rotate_broker_token(
            store=store,
            secret_id="BROKER",
            generate=lambda: TOKEN_SECRET_PLACEHOLDER,
        )
    assert store.versions == []


def test_rotation_refuses_a_short_key():
    store = _Store()
    with pytest.raises(RuntimeError):
        rotate_broker_token(
            store=store, secret_id="BROKER", generate=lambda: "short"
        )
    assert store.versions == []
