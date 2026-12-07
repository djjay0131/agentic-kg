"""Rotate the experiment broker's run-token signing key inside GCP (ADR-0014).

``python -m agentic_kg.rotate_broker_token_gcp`` runs as the dedicated
``broker-token-rotator-<env>`` identity, whose only permission is
``secretmanager.secretVersionAdder`` on the broker secret. It **generates** the
key with :func:`secrets.token_urlsafe` and writes it straight to Secret Manager.
The value never transits a GitHub runner, a log or a person.

The token is an HMAC signing key, not a provider credential: the API/worker read
it to sign and verify short-lived run tokens; the sandbox never reads it.

Environment: ``GOOGLE_CLOUD_PROJECT``, ``EXPERIMENT_BROKER_TOKEN_SECRET_ID``
(default ``EXPERIMENT_BROKER_TOKEN_SECRET``).

Exit codes: 0 = a new version was added; 1 = rotation failed; 2 = missing
configuration. No key material is ever logged.
"""

from __future__ import annotations

import logging
import os
import secrets
import sys
from collections.abc import Callable

from agentic_kg.agents.experiment_broker import TOKEN_SECRET_PLACEHOLDER
from agentic_kg.rotate_password import SecretStore

logger = logging.getLogger(__name__)

DEFAULT_SECRET_ID = "EXPERIMENT_BROKER_TOKEN_SECRET"
MIN_KEY_LENGTH = 32


def _generate() -> str:
    return secrets.token_urlsafe(48)


def rotate_broker_token(
    *,
    store: SecretStore,
    secret_id: str,
    generate: Callable[[], str] = _generate,
) -> str:
    """Generate a signing key and add it as a new Secret Manager version."""
    new_key = generate()
    if not new_key or new_key == TOKEN_SECRET_PLACEHOLDER:
        raise RuntimeError("refusing to install the placeholder as a signing key")
    if len(new_key) < MIN_KEY_LENGTH:
        raise RuntimeError("generated broker token is too short")
    name = store.add_version(secret_id, new_key)
    logger.info("Added broker token version %s", name)
    return name


def _required_env(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        logger.error("%s env var is required", name)
        sys.exit(2)
    return value


def main() -> None:
    """Entrypoint: generate and store a new broker signing-key version."""
    logging.basicConfig(
        level=os.environ.get("LOG_LEVEL", "INFO"),
        format="%(asctime)s - %(name)s - %(levelname)s - %(message)s",
    )
    project = _required_env("GOOGLE_CLOUD_PROJECT")
    secret_id = os.environ.get(
        "EXPERIMENT_BROKER_TOKEN_SECRET_ID", DEFAULT_SECRET_ID
    )
    try:
        rotate_broker_token(store=SecretStore(project), secret_id=secret_id)
    except Exception as exc:  # noqa: BLE001 - log type, never the value
        logger.error("broker token rotation failed: %s", type(exc).__name__)
        sys.exit(1)
    logger.info("broker token rotation complete; a new version was added")
    sys.exit(0)


if __name__ == "__main__":
    main()
