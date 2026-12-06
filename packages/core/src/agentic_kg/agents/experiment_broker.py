"""The experiment broker: metered, identity-gated access to real models.

ADR-0014. The sandbox never holds a provider key. It holds a short-lived,
single-experiment **run token**; the broker verifies that token (and the
caller's identity) and forwards an allow-listed chat/embedding call to the
provider. Every call is counted against server-side caps and logged by model,
token counts and cost -- never by prompt content.

This module is transport-agnostic and standard-library-only for the token,
ledger and cap logic, so it can be unit-tested without FastAPI, Google auth or a
network. ``OpenAICompatibleProvider`` / ``AnthropicProvider`` import ``httpx``
lazily. The API mounts :class:`BrokerService` behind
``/internal/experiments/broker/*`` (see
``agentic_kg_api.routers.experiment_broker``).

Known limitation, stated rather than hidden: the default ledger is in-memory per
process. The broker is pinned to one instance so the cap is authoritative; a
durable multi-instance ledger is a named follow-up (ADR-0014).
"""

from __future__ import annotations

import base64
import binascii
import hashlib
import hmac
import json
import logging
import os
import time
from dataclasses import asdict, dataclass, field
from typing import Any, Mapping, Optional, Protocol, runtime_checkable

from agentic_kg.agents.experiment_tiers import (
    TOKEN_SECRET_PLACEHOLDER,
    estimate_cost,
    is_embedding_model,
)
from agentic_kg.agents.experiment_tiers import (
    price_table as default_price_table,
)
from agentic_kg.agents.experiment_tiers import (
    server_caps as default_server_caps,
)

logger = logging.getLogger(__name__)

_TOKEN_VERSION = "v1"
_TOKEN_DEFAULT_TTL_SECONDS = 1800
_DEFAULT_PROJECTED_OUTPUT_TOKENS = 1024

#: ``TOKEN_SECRET_PLACEHOLDER`` is the public Terraform seed value; the broker
#: treats it exactly like "not configured" until the owner installs a generated
#: version (ADR-0007). Imported from :mod:`experiment_tiers`.


# =============================================================================
# Errors
# =============================================================================


class BrokerError(Exception):
    """Base class; ``code`` is a stable machine-readable reason."""

    code = "broker_error"
    status_code = 400

    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        if code:
            self.code = code


class BrokerAuthError(BrokerError):
    code = "auth"
    status_code = 401


class BrokerCapExceeded(BrokerError):
    code = "cap"
    status_code = 429


class BrokerModelNotAllowed(BrokerError):
    code = "model_not_allowed"
    status_code = 403


class BrokerProviderError(BrokerError):
    code = "provider_error"
    status_code = 502


class BrokerUnavailable(BrokerError):
    code = "unavailable"
    status_code = 503


# =============================================================================
# Run tokens
# =============================================================================


def _b64encode(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def _b64decode(value: str) -> bytes:
    padding = "=" * (-len(value) % 4)
    return base64.urlsafe_b64decode(value + padding)


def _canonical(payload: Mapping[str, Any]) -> bytes:
    return json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")


@dataclass
class BrokerCaps:
    """The hard limits for one experiment run."""

    max_requests: int = 40
    max_input_tokens: int = 60_000
    max_output_tokens: int = 20_000
    max_usd: float = 0.5
    wall_clock_seconds: int = 900

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any] | None) -> "BrokerCaps":
        data = data or {}

        def _int(value: Any, default: int) -> int:
            try:
                return int(value)
            except (TypeError, ValueError):
                return default

        def _float(value: Any, default: float) -> float:
            try:
                number = float(value)
            except (TypeError, ValueError):
                return default
            return default if number != number else number

        return cls(
            max_requests=_int(data.get("max_requests"), 40),
            max_input_tokens=_int(data.get("max_input_tokens"), 60_000),
            max_output_tokens=_int(data.get("max_output_tokens"), 20_000),
            max_usd=_float(data.get("max_usd"), 0.5),
            wall_clock_seconds=_int(data.get("wall_clock_seconds"), 900),
        )

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class RunTokenClaims:
    """The signed claims the worker mints for exactly one experiment."""

    run_id: str
    experiment_id: str
    tier: int
    models: list[str] = field(default_factory=list)
    datasets: list[str] = field(default_factory=list)
    caps: BrokerCaps = field(default_factory=BrokerCaps)
    issued_at: int = 0
    expires_at: int = 0

    def to_dict(self) -> dict[str, Any]:
        payload = asdict(self)
        payload["caps"] = self.caps.to_dict()
        return payload

    @classmethod
    def from_mapping(cls, data: Mapping[str, Any]) -> "RunTokenClaims":
        return cls(
            run_id=str(data.get("run_id") or ""),
            experiment_id=str(data.get("experiment_id") or ""),
            tier=int(data.get("tier") or 0),
            models=[str(m) for m in data.get("models") or []],
            datasets=[str(d) for d in data.get("datasets") or []],
            caps=BrokerCaps.from_mapping(data.get("caps")),
            issued_at=int(data.get("issued_at") or 0),
            expires_at=int(data.get("expires_at") or 0),
        )


def _require_secret(secret: str | None) -> str:
    if not secret or secret == TOKEN_SECRET_PLACEHOLDER:
        raise BrokerUnavailable(
            "the broker run-token signing secret is not configured",
            code="no_signing_secret",
        )
    return secret


def sign_run_token(
    claims: RunTokenClaims,
    secret: str,
    *,
    now: int | None = None,
    ttl_seconds: int = _TOKEN_DEFAULT_TTL_SECONDS,
) -> str:
    """Mint a compact signed token. The sandbox receives this, never the secret."""
    secret = _require_secret(secret)
    now = int(time.time() if now is None else now)
    if not claims.issued_at:
        claims.issued_at = now
    if not claims.expires_at:
        claims.expires_at = now + max(1, ttl_seconds)
    payload = _b64encode(_canonical(claims.to_dict()))
    signing_input = f"{_TOKEN_VERSION}.{payload}".encode("ascii")
    signature = hmac.new(secret.encode("utf-8"), signing_input, hashlib.sha256).digest()
    return f"{_TOKEN_VERSION}.{payload}.{_b64encode(signature)}"


def verify_run_token(
    token: str,
    secret: str,
    *,
    now: int | None = None,
) -> RunTokenClaims:
    """Verify signature and expiry; raise ``BrokerAuthError`` on any defect."""
    secret = _require_secret(secret)
    if not token or token.count(".") != 2:
        raise BrokerAuthError("malformed run token", code="token_malformed")
    version, payload, signature = token.split(".", 2)
    if version != _TOKEN_VERSION:
        raise BrokerAuthError(
            f"unsupported run token version {version!r}", code="token_version"
        )
    signing_input = f"{version}.{payload}".encode("ascii")
    expected = hmac.new(
        secret.encode("utf-8"), signing_input, hashlib.sha256
    ).digest()
    try:
        provided = _b64decode(signature)
    except (ValueError, binascii.Error) as exc:
        raise BrokerAuthError(
            "malformed run token signature", code="token_malformed"
        ) from exc
    if not hmac.compare_digest(expected, provided):
        raise BrokerAuthError("run token signature is invalid", code="token_bad_signature")
    try:
        claims_data = json.loads(_b64decode(payload))
    except (ValueError, json.JSONDecodeError) as exc:
        raise BrokerAuthError("malformed run token payload", code="token_malformed") from exc
    claims = RunTokenClaims.from_mapping(claims_data)
    now = int(time.time() if now is None else now)
    if claims.expires_at and now >= claims.expires_at:
        raise BrokerAuthError("run token has expired", code="token_expired")
    return claims


def mint_run_token(
    *,
    run_id: str,
    experiment_id: str,
    tier: int,
    models: list[str],
    datasets: list[str],
    caps: Mapping[str, Any],
    secret: str,
    now: int | None = None,
    ttl_seconds: int = _TOKEN_DEFAULT_TTL_SECONDS,
) -> str:
    """Convenience wrapper used by the evaluation agent."""
    claims = RunTokenClaims(
        run_id=run_id,
        experiment_id=experiment_id,
        tier=int(tier),
        models=list(models),
        datasets=list(datasets),
        caps=BrokerCaps.from_mapping(caps),
        issued_at=0,
        expires_at=0,
    )
    return sign_run_token(claims, secret, now=now, ttl_seconds=ttl_seconds)


# =============================================================================
# Ledger
# =============================================================================


@dataclass
class Usage:
    """Cumulative usage for one run."""

    requests: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    embeddings: int = 0
    cost_usd: float = 0.0
    models: list[str] = field(default_factory=list)
    over_cap: bool = False
    started_at: float = 0.0
    last_call_at: float = 0.0

    def add(
        self,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        cost_usd: float,
        now: float,
        embeddings: int = 0,
    ) -> None:
        self.requests += 1
        self.input_tokens += max(0, input_tokens)
        self.output_tokens += max(0, output_tokens)
        self.embeddings += max(0, embeddings)
        self.cost_usd = round(self.cost_usd + max(0.0, cost_usd), 8)
        if model and model not in self.models:
            self.models.append(model)
        if not self.started_at:
            self.started_at = now
        self.last_call_at = now


class Ledger(Protocol):
    """Where per-run usage is kept. The default is process memory."""

    def get(self, run_id: str) -> Usage: ...

    def save(self, run_id: str, usage: Usage) -> None: ...


class InMemoryLedger:
    def __init__(self) -> None:
        self._runs: dict[str, Usage] = {}

    def get(self, run_id: str) -> Usage:
        return self._runs.setdefault(run_id, Usage())

    def save(self, run_id: str, usage: Usage) -> None:
        self._runs[run_id] = usage


def estimate_tokens(text: str) -> int:
    """A cheap, deterministic upper-ish estimate for pre-call cap checks."""
    if not text:
        return 1
    return max(1, (len(text) + 3) // 4)


def _messages_text(messages: list[Mapping[str, Any]]) -> str:
    parts: list[str] = []
    for message in messages or []:
        content = message.get("content")
        if isinstance(content, str):
            parts.append(content)
        elif content is not None:
            parts.append(json.dumps(content, default=str))
    return "\n".join(parts)


# =============================================================================
# Providers
# =============================================================================


@dataclass
class ProviderResult:
    content: str
    input_tokens: int
    output_tokens: int


@dataclass
class ProviderEmbedding:
    embeddings: list[list[float]]
    input_tokens: int


@runtime_checkable
class Provider(Protocol):
    def chat(
        self,
        *,
        model: str,
        messages: list[Mapping[str, Any]],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> ProviderResult: ...

    def embed(
        self,
        *,
        model: str,
        texts: list[str],
        timeout: float,
    ) -> ProviderEmbedding: ...


class FakeProvider:
    """Deterministic provider for tests and the ``sandbox-check`` probe.

    It is real broker code around a fake transport: token validation, caps and
    cost accounting all run exactly as in production.
    """

    def __init__(
        self,
        *,
        reply: str = "ok",
        embedding: list[float] | None = None,
        input_tokens: int | None = None,
        output_tokens: int | None = None,
        fail: bool = False,
    ) -> None:
        self.reply = reply
        self.embedding = embedding or [0.1, 0.2, 0.3]
        self.input_tokens = input_tokens
        self.output_tokens = output_tokens
        self.fail = fail
        self.calls: list[dict[str, Any]] = []

    def chat(
        self,
        *,
        model: str,
        messages: list[Mapping[str, Any]],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> ProviderResult:
        if self.fail:
            raise BrokerProviderError("fake provider failure")
        self.calls.append(
            {
                "kind": "chat",
                "model": model,
                "messages": messages,
                "max_tokens": max_tokens,
            }
        )
        text = _messages_text(messages)
        return ProviderResult(
            content=self.reply,
            input_tokens=(
                self.input_tokens if self.input_tokens is not None else estimate_tokens(text)
            ),
            output_tokens=(
                self.output_tokens
                if self.output_tokens is not None
                else estimate_tokens(self.reply)
            ),
        )

    def embed(
        self,
        *,
        model: str,
        texts: list[str],
        timeout: float,
    ) -> ProviderEmbedding:
        if self.fail:
            raise BrokerProviderError("fake provider failure")
        self.calls.append({"kind": "embed", "model": model, "texts": texts})
        total = sum(estimate_tokens(text) for text in texts) or 1
        return ProviderEmbedding(
            embeddings=[list(self.embedding) for _ in texts],
            input_tokens=(
                self.input_tokens if self.input_tokens is not None else total
            ),
        )


class OpenAICompatibleProvider:
    """OpenAI chat + embeddings. The key is read from the platform env only."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.openai.com/v1",
        embedding_base_url: str | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("OPENAI_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.embedding_base_url = (embedding_base_url or base_url).rstrip("/")

    def _key(self) -> str:
        if not self.api_key:
            raise BrokerProviderError(
                "the broker has no OpenAI key configured", code="no_provider_key"
            )
        return self.api_key

    def chat(
        self,
        *,
        model: str,
        messages: list[Mapping[str, Any]],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> ProviderResult:
        import httpx

        response = httpx.post(
            f"{self.base_url}/chat/completions",
            headers={"Authorization": f"Bearer {self._key()}"},
            json={
                "model": model,
                "messages": list(messages),
                "max_tokens": max_tokens,
                "temperature": temperature,
            },
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BrokerProviderError(
                f"provider chat failed ({response.status_code})",
                code="provider_http_error",
            )
        body = response.json()
        choices = body.get("choices") or []
        content = ""
        if choices:
            content = str((choices[0].get("message") or {}).get("content") or "")
        usage = body.get("usage") or {}
        return ProviderResult(
            content=content,
            input_tokens=int(usage.get("prompt_tokens") or 0),
            output_tokens=int(usage.get("completion_tokens") or 0),
        )

    def embed(
        self,
        *,
        model: str,
        texts: list[str],
        timeout: float,
    ) -> ProviderEmbedding:
        import httpx

        response = httpx.post(
            f"{self.embedding_base_url}/embeddings",
            headers={"Authorization": f"Bearer {self._key()}"},
            json={"model": model, "input": texts},
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BrokerProviderError(
                f"provider embeddings failed ({response.status_code})",
                code="provider_http_error",
            )
        body = response.json()
        embeddings = [
            list(item.get("embedding") or []) for item in body.get("data") or []
        ]
        usage = body.get("usage") or {}
        return ProviderEmbedding(
            embeddings=embeddings,
            input_tokens=int(usage.get("prompt_tokens") or 0),
        )


class AnthropicProvider:
    """Anthropic messages API (chat only; embeddings are OpenAI-compatible)."""

    def __init__(
        self,
        *,
        api_key: str | None = None,
        base_url: str = "https://api.anthropic.com/v1",
        embeddings: Provider | None = None,
    ) -> None:
        self.api_key = api_key or os.getenv("ANTHROPIC_API_KEY", "")
        self.base_url = base_url.rstrip("/")
        self.embeddings = embeddings or OpenAICompatibleProvider()

    def chat(
        self,
        *,
        model: str,
        messages: list[Mapping[str, Any]],
        max_tokens: int,
        temperature: float,
        timeout: float,
    ) -> ProviderResult:
        import httpx

        if not self.api_key:
            raise BrokerProviderError(
                "the broker has no Anthropic key configured", code="no_provider_key"
            )
        system = "\n".join(
            str(m.get("content") or "")
            for m in messages
            if m.get("role") == "system"
        )
        anthropic_messages = [
            {"role": m.get("role"), "content": m.get("content")}
            for m in messages
            if m.get("role") in {"user", "assistant"}
        ]
        payload: dict[str, Any] = {
            "model": model,
            "max_tokens": max_tokens,
            "temperature": temperature,
            "messages": anthropic_messages,
        }
        if system:
            payload["system"] = system
        response = httpx.post(
            f"{self.base_url}/messages",
            headers={
                "x-api-key": self.api_key,
                "anthropic-version": "2023-06-01",
            },
            json=payload,
            timeout=timeout,
        )
        if response.status_code >= 400:
            raise BrokerProviderError(
                f"provider chat failed ({response.status_code})",
                code="provider_http_error",
            )
        body = response.json()
        content = "".join(
            str(block.get("text") or "")
            for block in body.get("content") or []
            if isinstance(block, dict)
        )
        usage = body.get("usage") or {}
        return ProviderResult(
            content=content,
            input_tokens=int(usage.get("input_tokens") or 0),
            output_tokens=int(usage.get("output_tokens") or 0),
        )

    def embed(
        self,
        *,
        model: str,
        texts: list[str],
        timeout: float,
    ) -> ProviderEmbedding:
        return self.embeddings.embed(model=model, texts=texts, timeout=timeout)


def provider_for_model(model: str, *, providers: Mapping[str, Provider] | None = None) -> Provider:
    """Route a model id to a provider by prefix."""
    providers = providers or {}
    if is_embedding_model(model):
        return providers.get("embedding") or providers.get("openai") or OpenAICompatibleProvider()
    if model.lower().startswith("claude"):
        return providers.get("anthropic") or AnthropicProvider()
    return providers.get("openai") or OpenAICompatibleProvider()


# =============================================================================
# Broker service
# =============================================================================


@dataclass
class BrokerRequestContext:
    """Verified facts about one brokered call."""

    claims: RunTokenClaims
    caps: BrokerCaps
    usage: Usage


class BrokerService:
    """Verify, meter and forward one experiment's model calls."""

    def __init__(
        self,
        *,
        secret: str,
        provider: Provider | None = None,
        providers: Mapping[str, Provider] | None = None,
        ledger: Ledger | None = None,
        server_caps: Mapping[str, Any] | None = None,
        prices: Mapping[str, Mapping[str, float]] | None = None,
        caller_allowlist: set[str] | None = None,
        clock: Any = time.time,
        request_timeout: float = 60.0,
        environ: Mapping[str, str] | None = None,
    ) -> None:
        self.secret = secret
        self.provider = provider
        self.providers = dict(providers or {})
        self.ledger = ledger or InMemoryLedger()
        self.server = BrokerCaps.from_mapping(
            dict(default_server_caps(environ)) if server_caps is None else server_caps
        )
        self.prices = dict(prices or default_price_table(environ))
        self.caller_allowlist = set(caller_allowlist or set())
        self.clock = clock
        self.request_timeout = request_timeout

    # -- auth -------------------------------------------------------------
    def _caller_allowed(self, caller: str | None) -> bool:
        if not self.caller_allowlist:
            return True
        return bool(caller) and caller in self.caller_allowlist

    def verify(
        self, run_token: str, *, caller: str | None = None
    ) -> BrokerRequestContext:
        claims = verify_run_token(run_token, self.secret, now=int(self.clock()))
        if not self._caller_allowed(caller):
            raise BrokerAuthError(
                "caller is not the experiment service account",
                code="caller_not_allowed",
            )
        caps = self._effective_caps(claims.caps)
        usage = self.ledger.get(claims.run_id)
        return BrokerRequestContext(claims=claims, caps=caps, usage=usage)

    def _effective_caps(self, token_caps: BrokerCaps) -> BrokerCaps:
        """The token may narrow the server caps, never widen them."""
        return BrokerCaps(
            max_requests=min(token_caps.max_requests, self.server.max_requests),
            max_input_tokens=min(
                token_caps.max_input_tokens, self.server.max_input_tokens
            ),
            max_output_tokens=min(
                token_caps.max_output_tokens, self.server.max_output_tokens
            ),
            max_usd=min(token_caps.max_usd, self.server.max_usd),
            wall_clock_seconds=min(
                token_caps.wall_clock_seconds, self.server.wall_clock_seconds
            ),
        )

    def _check_wall_clock(self, ctx: BrokerRequestContext) -> None:
        elapsed = self.clock() - ctx.claims.issued_at
        if ctx.claims.issued_at and elapsed > ctx.caps.wall_clock_seconds:
            raise BrokerCapExceeded(
                f"wall-clock cap of {ctx.caps.wall_clock_seconds}s exceeded",
                code="cap_wall_clock",
            )

    def _check_model(self, ctx: BrokerRequestContext, model: str) -> None:
        if not model or model not in ctx.claims.models:
            raise BrokerModelNotAllowed(
                f"model {model!r} is not on this run's allow-list "
                f"({ctx.claims.models})",
                code="model_not_allowed",
            )
        if model not in self.prices:
            raise BrokerModelNotAllowed(
                f"model {model!r} has no configured price and cannot be metered",
                code="model_not_priced",
            )

    def _precheck(
        self,
        ctx: BrokerRequestContext,
        *,
        estimated_input_tokens: int,
        projected_output_tokens: int,
        model: str,
    ) -> None:
        if ctx.usage.over_cap:
            raise BrokerCapExceeded(
                "this run already exceeded a cap; further calls are refused",
                code="cap_already_exceeded",
            )
        if ctx.usage.requests + 1 > ctx.caps.max_requests:
            raise BrokerCapExceeded(
                f"request cap of {ctx.caps.max_requests} reached",
                code="cap_requests",
            )
        if ctx.usage.input_tokens + estimated_input_tokens > ctx.caps.max_input_tokens:
            raise BrokerCapExceeded(
                f"input-token cap of {ctx.caps.max_input_tokens} would be exceeded",
                code="cap_input_tokens",
            )
        if (
            ctx.usage.output_tokens + projected_output_tokens
            > ctx.caps.max_output_tokens
        ):
            raise BrokerCapExceeded(
                f"output-token cap of {ctx.caps.max_output_tokens} would be exceeded",
                code="cap_output_tokens",
            )
        projected_cost = estimate_cost(
            model,
            estimated_input_tokens,
            projected_output_tokens,
            environ={"EXPERIMENT_MODEL_PRICES": json.dumps(self.prices)},
        )
        if ctx.usage.cost_usd + projected_cost > ctx.caps.max_usd:
            raise BrokerCapExceeded(
                f"USD cap of ${ctx.caps.max_usd:.4f} would be exceeded "
                f"(spent ${ctx.usage.cost_usd:.4f}, projected "
                f"${projected_cost:.4f})",
                code="cap_usd",
            )

    def _record(
        self,
        ctx: BrokerRequestContext,
        *,
        model: str,
        input_tokens: int,
        output_tokens: int,
        embeddings: int = 0,
    ) -> float:
        prices = self.prices.get(model, {})
        cost = (
            max(0, input_tokens) * prices.get("input", 0.0)
            + max(0, output_tokens) * prices.get("output", 0.0)
        ) / 1_000_000.0
        ctx.usage.add(
            model=model,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cost_usd=cost,
            now=self.clock(),
            embeddings=embeddings,
        )
        # Mark a run over-cap if the *actual* usage crossed a limit even though
        # the pre-call estimate did not; later calls are then refused.
        if (
            ctx.usage.requests > ctx.caps.max_requests
            or ctx.usage.input_tokens > ctx.caps.max_input_tokens
            or ctx.usage.output_tokens > ctx.caps.max_output_tokens
            or ctx.usage.cost_usd > ctx.caps.max_usd
        ):
            ctx.usage.over_cap = True
        self.ledger.save(ctx.claims.run_id, ctx.usage)
        logger.info(
            "broker call run=%s model=%s in=%d out=%d cost_usd=%.6f "
            "requests=%d total_usd=%.6f",
            ctx.claims.run_id,
            model,
            input_tokens,
            output_tokens,
            cost,
            ctx.usage.requests,
            ctx.usage.cost_usd,
        )
        return cost

    # -- operations -------------------------------------------------------
    def chat(
        self,
        run_token: str,
        *,
        model: str,
        messages: list[Mapping[str, Any]],
        max_tokens: int = 1024,
        temperature: float = 0.0,
        caller: str | None = None,
    ) -> dict[str, Any]:
        ctx = self.verify(run_token, caller=caller)
        self._check_wall_clock(ctx)
        self._check_model(ctx, model)
        estimated_input = estimate_tokens(_messages_text(messages))
        projected_output = max(1, int(max_tokens or _DEFAULT_PROJECTED_OUTPUT_TOKENS))
        self._precheck(
            ctx,
            estimated_input_tokens=estimated_input,
            projected_output_tokens=projected_output,
            model=model,
        )
        provider = self.provider or provider_for_model(model, providers=self.providers)
        try:
            result = provider.chat(
                model=model,
                messages=messages,
                max_tokens=projected_output,
                temperature=temperature,
                timeout=self.request_timeout,
            )
        except BrokerError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalised for the caller
            raise BrokerProviderError(
                f"provider call failed: {type(exc).__name__}", code="provider_error"
            ) from exc
        cost = self._record(
            ctx,
            model=model,
            input_tokens=result.input_tokens,
            output_tokens=result.output_tokens,
        )
        return {
            "content": result.content,
            "model": model,
            "usage": {
                "input_tokens": result.input_tokens,
                "output_tokens": result.output_tokens,
                "cost_usd": cost,
            },
            "run": self._summary(ctx),
        }

    def embed(
        self,
        run_token: str,
        *,
        model: str,
        input: str | list[str],  # noqa: A002 - matches the provider API
        caller: str | None = None,
    ) -> dict[str, Any]:
        ctx = self.verify(run_token, caller=caller)
        self._check_wall_clock(ctx)
        self._check_model(ctx, model)
        texts = [input] if isinstance(input, str) else list(input)
        estimated_input = sum(estimate_tokens(text) for text in texts) or 1
        self._precheck(
            ctx,
            estimated_input_tokens=estimated_input,
            projected_output_tokens=0,
            model=model,
        )
        provider = self.provider or provider_for_model(model, providers=self.providers)
        try:
            result = provider.embed(
                model=model, texts=texts, timeout=self.request_timeout
            )
        except BrokerError:
            raise
        except Exception as exc:  # noqa: BLE001 - normalised for the caller
            raise BrokerProviderError(
                f"provider call failed: {type(exc).__name__}", code="provider_error"
            ) from exc
        cost = self._record(
            ctx,
            model=model,
            input_tokens=result.input_tokens,
            output_tokens=0,
            embeddings=len(result.embeddings),
        )
        return {
            "embeddings": result.embeddings,
            "model": model,
            "usage": {
                "input_tokens": result.input_tokens,
                "output_tokens": 0,
                "cost_usd": cost,
            },
            "run": self._summary(ctx),
        }

    def usage(self, run_token: str, *, caller: str | None = None) -> dict[str, Any]:
        ctx = self.verify(run_token, caller=caller)
        return self._summary(ctx)

    def usage_for_run(self, run_id: str) -> dict[str, Any]:
        """Read usage without a token (internal/admin use only)."""
        usage = self.ledger.get(run_id)
        return {
            "run_id": run_id,
            "requests": usage.requests,
            "input_tokens": usage.input_tokens,
            "output_tokens": usage.output_tokens,
            "embeddings": usage.embeddings,
            "cost_usd": round(usage.cost_usd, 8),
            "models": list(usage.models),
            "over_cap": usage.over_cap,
        }

    def _summary(self, ctx: BrokerRequestContext) -> dict[str, Any]:
        return {
            "run_id": ctx.claims.run_id,
            "experiment_id": ctx.claims.experiment_id,
            "tier": ctx.claims.tier,
            "requests": ctx.usage.requests,
            "input_tokens": ctx.usage.input_tokens,
            "output_tokens": ctx.usage.output_tokens,
            "embeddings": ctx.usage.embeddings,
            "cost_usd": round(ctx.usage.cost_usd, 8),
            "models": list(ctx.usage.models),
            "over_cap": ctx.usage.over_cap,
            "caps": ctx.caps.to_dict(),
        }


# =============================================================================
# Worker-side client
# =============================================================================


class HttpBrokerClient:
    """Reads a run's usage summary from the broker (worker side).

    The worker minted the run token, so it can present that token to the usage
    endpoint. An identity token is added from the metadata server when an
    audience is configured; in local tests the direct :class:`BrokerService` is
    injected instead.
    """

    def __init__(
        self,
        *,
        base_url: str,
        audience: str = "",
        timeout: float = 15.0,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self.audience = audience
        self.timeout = timeout

    def _headers(self, run_token: str) -> dict[str, str]:
        headers = {
            "X-Experiment-Run-Token": run_token,
            "Content-Type": "application/json",
        }
        if self.audience:
            token = _metadata_id_token(self.audience)
            if token:
                headers["Authorization"] = f"Bearer {token}"
        return headers

    def usage(self, run_token: str) -> dict[str, Any]:
        import httpx

        run_id = verify_run_token_unsafe_run_id(run_token)
        response = httpx.get(
            f"{self.base_url}/internal/experiments/broker/usage/{run_id}",
            headers=self._headers(run_token),
            timeout=self.timeout,
        )
        if response.status_code >= 400:
            raise BrokerError(
                f"usage read failed ({response.status_code})",
                code="usage_http_error",
            )
        return response.json()


def verify_run_token_unsafe_run_id(token: str) -> str:
    """Read the run id from a token *without* verifying it (URL only)."""
    try:
        version, payload, _ = token.split(".", 2)
        data = json.loads(_b64decode(payload))
        return str(data.get("run_id") or "")
    except (ValueError, KeyError, json.JSONDecodeError):
        return ""


def _metadata_id_token(audience: str) -> Optional[str]:
    """Best-effort metadata-server identity token; never raises."""
    import urllib.parse
    import urllib.request

    query = urllib.parse.urlencode({"audience": audience, "format": "full"})
    url = (
        "http://metadata.google.internal/computeMetadata/v1/instance/"
        f"service-accounts/default/identity?{query}"
    )
    try:
        request = urllib.request.Request(
            url, headers={"Metadata-Flavor": "Google"}
        )
        with urllib.request.urlopen(request, timeout=5) as response:
            return response.read().decode("utf-8")
    except Exception:  # noqa: BLE001 - absence of a metadata server is normal
        return None


def caller_from_request_headers(headers: Mapping[str, str]) -> str | None:
    """The caller identity the API dependency verified (transport-agnostic)."""
    return headers.get("x-broker-caller") or None


#: Public alias for deploy probes that need the sandbox's identity token.
metadata_id_token = _metadata_id_token
