"""Internal experiment broker endpoints (ADR-0014).

The experiment Job reaches these routes through a narrow Terraform egress path.
A call is accepted only with the experiment identity token *and* a short-lived run
token; the broker meters every call against server-side caps. The provider key
stays in the API process and is never sent to the sandbox.

This router is intentionally separate from the human/IAP routers: the caller is a
service identity, not a person, and the route is not exposed to the UI.
"""

from __future__ import annotations

import logging
import os
from typing import Any, Optional

from agentic_kg.agents.experiment_broker import (
    BrokerCapExceeded,
    BrokerError,
    BrokerProviderError,
    BrokerService,
    BrokerUnavailable,
    InMemoryLedger,
)
from agentic_kg.agents.experiment_tiers import (
    TOKEN_SECRET_PLACEHOLDER,
)
from agentic_kg.agents.experiment_tiers import (
    server_caps as configured_server_caps,
)
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

logger = logging.getLogger(__name__)

router = APIRouter(
    prefix="/internal/experiments/broker",
    tags=["experiment-broker"],
)

_service: BrokerService | None = None


def reset_broker_service() -> None:
    """Test hook: forget the singleton (env or overrides changed)."""
    global _service
    _service = None


def _csv(value: str) -> set[str]:
    return {item.strip() for item in value.split(",") if item.strip()}


def _build_ledger():
    """The durable per-run ledger, or ``None`` when it cannot be built.

    The durable ledger is the default: the API is a multi-instance service, so
    an in-memory ledger would let each instance spend the full cap. The
    ``memory`` backend exists only for local runs and tests; a production
    deployment that cannot build the Neo4j ledger has no broker (fail closed)
    until the reviewer sets ``EXPERIMENT_BROKER_LEDGER_BACKEND=memory`` on a
    test service.
    """
    backend = os.getenv("EXPERIMENT_BROKER_LEDGER_BACKEND", "neo4j").strip().lower()
    if backend == "memory":
        return InMemoryLedger()
    try:
        from agentic_kg.agents.experiment_ledger import Neo4jLedger

        from agentic_kg_api.dependencies import get_repo

        namespace = os.getenv("KGCS_CANONICAL_NAMESPACE", "canon")
        return Neo4jLedger(get_repo(), namespace=namespace)
    except Exception as exc:  # noqa: BLE001 - a missing ledger disables the broker
        logger.error(
            "experiment broker ledger unavailable (%s); refusing to meter "
            "without a durable store",
            type(exc).__name__,
        )
        return None


def _load_previous_secrets() -> list[str]:
    """The previous rotated signing key, so a rotation does not kill live runs.

    The current key is the env-injected ``EXPERIMENT_BROKER_TOKEN_SECRET``. The
    rotation Job maintains the Secret Manager alias ``previous``; the broker
    reads it through the alias. It is optional: before the first rotation
    there is no previous key and every token is signed with the current one.
    """
    raw = os.getenv("EXPERIMENT_BROKER_TOKEN_SECRET_PREVIOUS", "").strip()
    if raw:
        return [item.strip() for item in raw.split(",") if item.strip()]
    secret_id = os.getenv(
        "EXPERIMENT_BROKER_TOKEN_SECRET_ID", "EXPERIMENT_BROKER_TOKEN_SECRET"
    ).strip()
    project = (
        os.getenv("GOOGLE_CLOUD_PROJECT") or os.getenv("GCP_PROJECT") or ""
    ).strip()
    if not project or not secret_id:
        return []
    try:
        from agentic_kg.rotate_password import SecretStore

        value = SecretStore(project).access_version(secret_id, "previous")
    except Exception as exc:  # noqa: BLE001 - no alias yet is normal
        logger.info(
            "broker previous signing key not loaded (%s); only the current key "
            "is accepted",
            type(exc).__name__,
        )
        return []
    if not value or value == TOKEN_SECRET_PLACEHOLDER:
        return []
    return [value]


def build_broker_service() -> BrokerService | None:
    """Build the broker from the platform env, or ``None`` when unconfigured."""
    secret = os.getenv("EXPERIMENT_BROKER_TOKEN_SECRET", "").strip()
    if not secret or secret == TOKEN_SECRET_PLACEHOLDER:
        return None
    ledger = _build_ledger()
    if ledger is None:
        return None
    callers = _csv(os.getenv("EXPERIMENT_BROKER_ALLOWED_CALLERS", ""))
    if not callers:
        # Fail closed: an empty allow-list must not mean "any project identity".
        logger.error(
            "EXPERIMENT_BROKER_ALLOWED_CALLERS is empty; the broker will deny "
            "every caller until the experiment service account is named"
        )
        callers = {"__broker_callers_not_configured__"}
    return BrokerService(
        secret=secret,
        previous_secrets=_load_previous_secrets(),
        ledger=ledger,
        server_caps=configured_server_caps(),
        caller_allowlist=callers,
    )


def get_broker_service() -> BrokerService | None:
    global _service
    if _service is None:
        _service = build_broker_service()
    return _service


def require_broker_caller(
    request: Request,
    x_broker_caller: Optional[str] = Header(default=None),
    authorization: Optional[str] = Header(default=None),
) -> str:
    """Verify the caller is the experiment service identity.

    Production verifies a Google-signed ID token for ``EXPERIMENT_BROKER_AUDIENCE``
    and returns its email. The service's allow-list is applied by the broker.
    ``EXPERIMENT_BROKER_ALLOW_UNVERIFIED_CALLER`` is a local/test escape hatch and
    is refused when the API is running in IAP mode.
    """
    allow_unverified = os.getenv(
        "EXPERIMENT_BROKER_ALLOW_UNVERIFIED_CALLER", "false"
    ).strip().lower() in {"1", "true", "yes", "on"}
    auth_mode = os.getenv("AUTH_MODE", "dev").strip().lower()
    if allow_unverified and auth_mode != "iap":
        caller = (x_broker_caller or "").strip()
        if caller:
            return caller
        if auth_mode == "dev":
            return "dev"
    token = ""
    if authorization and authorization.lower().startswith("bearer "):
        token = authorization.split(" ", 1)[1].strip()
    if not token:
        raise HTTPException(status_code=401, detail="missing broker identity token")
    audience = os.getenv("EXPERIMENT_BROKER_AUDIENCE", "").strip()
    if not audience:
        raise HTTPException(
            status_code=503, detail="broker audience is not configured"
        )
    try:
        from google.auth.transport import requests as google_requests
        from google.oauth2 import id_token

        claims = id_token.verify_oauth2_token(
            token, google_requests.Request(), audience
        )
    except Exception as exc:  # noqa: BLE001 - auth failure is a 401
        logger.warning("broker identity token rejected: %s", type(exc).__name__)
        raise HTTPException(
            status_code=401, detail="broker identity token could not be verified"
        ) from exc
    email = str(claims.get("email") or "")
    if not email:
        raise HTTPException(status_code=401, detail="broker identity has no email")
    return email


class BrokerChatRequest(BaseModel):
    model: str
    messages: list[dict[str, Any]] = Field(default_factory=list)
    max_tokens: int = 1024
    temperature: float = 0.0


class BrokerEmbedRequest(BaseModel):
    model: str
    input: str | list[str]


def _run_token(x_experiment_run_token: Optional[str]) -> str:
    if not x_experiment_run_token:
        raise HTTPException(status_code=401, detail="missing experiment run token")
    return x_experiment_run_token


def _raise(exc: BrokerError) -> None:
    status = getattr(exc, "status_code", 400)
    raise HTTPException(status_code=status, detail=f"{exc.code}: {exc}") from exc


_INTERNAL_ERROR_DETAIL_LIMIT = 300
_SECRET_ENV_NAMES = (
    "OPENAI_API_KEY",
    "ANTHROPIC_API_KEY",
    "EXPERIMENT_BROKER_TOKEN_SECRET",
    "EXPERIMENT_BROKER_TOKEN_SECRET_PREVIOUS",
)


def _redact_secrets(text: str) -> str:
    for name in _SECRET_ENV_NAMES:
        secret = os.getenv(name, "").strip()
        if secret:
            text = text.replace(secret, "[redacted]")
    return text


def _internal_error_detail(exc: BaseException) -> str:
    """A short, secret-redacted detail for an unexpected broker exception."""
    message = " ".join(str(exc).split())
    message = _redact_secrets(message)
    prefix = f"broker_internal_error: {type(exc).__name__}"
    detail = f"{prefix}: {message}" if message else prefix
    if len(detail) > _INTERNAL_ERROR_DETAIL_LIMIT:
        detail = detail[: _INTERNAL_ERROR_DETAIL_LIMIT - 3].rstrip() + "..."
    return detail


@router.post("/chat")
def broker_chat(
    body: BrokerChatRequest,
    caller: str = Depends(require_broker_caller),
    service: Optional[BrokerService] = Depends(get_broker_service),
    x_experiment_run_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    if service is None:
        raise HTTPException(status_code=503, detail="broker is not configured")
    token = _run_token(x_experiment_run_token)
    try:
        return service.chat(
            token,
            model=body.model,
            messages=body.messages,
            max_tokens=body.max_tokens,
            temperature=body.temperature,
            caller=caller,
        )
    except (BrokerCapExceeded, BrokerUnavailable, BrokerProviderError) as exc:
        _raise(exc)
    except BrokerError as exc:
        _raise(exc)
    except Exception as exc:  # noqa: BLE001 - never answer a bare 500
        logger.exception("broker chat failed with an unexpected error")
        raise HTTPException(
            status_code=500, detail=_internal_error_detail(exc)
        ) from exc


@router.post("/embed")
def broker_embed(
    body: BrokerEmbedRequest,
    caller: str = Depends(require_broker_caller),
    service: Optional[BrokerService] = Depends(get_broker_service),
    x_experiment_run_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    if service is None:
        raise HTTPException(status_code=503, detail="broker is not configured")
    token = _run_token(x_experiment_run_token)
    try:
        return service.embed(
            token, model=body.model, input=body.input, caller=caller
        )
    except BrokerError as exc:
        _raise(exc)
    except Exception as exc:  # noqa: BLE001 - never answer a bare 500
        logger.exception("broker embed failed with an unexpected error")
        raise HTTPException(
            status_code=500, detail=_internal_error_detail(exc)
        ) from exc


@router.get("/usage/{run_id}")
def broker_usage(
    run_id: str,
    caller: str = Depends(require_broker_caller),
    service: Optional[BrokerService] = Depends(get_broker_service),
    x_experiment_run_token: Optional[str] = Header(default=None),
) -> dict[str, Any]:
    if service is None:
        raise HTTPException(status_code=503, detail="broker is not configured")
    token = _run_token(x_experiment_run_token)
    try:
        usage = service.usage(token, caller=caller)
    except BrokerError as exc:
        _raise(exc)
    except Exception as exc:  # noqa: BLE001 - never answer a bare 500
        logger.exception("broker usage failed with an unexpected error")
        raise HTTPException(
            status_code=500, detail=_internal_error_detail(exc)
        ) from exc
    if usage.get("run_id") != run_id:
        raise HTTPException(
            status_code=404, detail="run token does not name this run"
        )
    return usage
