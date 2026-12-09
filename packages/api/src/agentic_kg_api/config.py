"""API configuration."""

from __future__ import annotations

import os
from dataclasses import dataclass, field

#: The non-secret version Terraform seeds into the ``API_KEY`` Secret Manager
#: secret so Cloud Run can create the API revision before the first rotation.
#: It is public (it is in this repository), so treating it as a valid key would
#: be an open door. It means "auth not configured", exactly like an empty value.
API_KEY_PLACEHOLDER = "unset-seed-not-an-api-key"

AUTH_MODE_DEV = "dev"
AUTH_MODE_IAP = "iap"

#: The most a machine caller can be. User management stays a human action.
_MACHINE_ROLE_CEILING = "reviewer"


def _machine_role(value: str) -> str:
    """Clamp the machine role to viewer/reviewer (never admin).

    ``viewer`` is the default: a machine caller's mutating access is governed by
    the explicit ``MACHINE_ALLOWED_ROUTES`` set, not by a broad role. An
    unset/invalid value fails closed to ``viewer``.
    """
    role = (value or "").strip().lower()
    if role in {"viewer", _MACHINE_ROLE_CEILING}:
        return role
    return "viewer"


def _auth_mode() -> str:
    """Return the configured human-auth mode, failing closed on typos."""
    value = os.getenv("AUTH_MODE", AUTH_MODE_DEV).strip().lower()
    if value == AUTH_MODE_DEV:
        return AUTH_MODE_DEV
    if value == AUTH_MODE_IAP:
        return AUTH_MODE_IAP
    return AUTH_MODE_IAP


@dataclass
class APIConfig:
    """API server configuration."""

    host: str = field(default_factory=lambda: os.getenv("API_HOST", "0.0.0.0"))
    port: int = field(default_factory=lambda: int(os.getenv("API_PORT", "8000")))
    debug: bool = field(default_factory=lambda: os.getenv("API_DEBUG", "false").lower() == "true")
    cors_origins: list[str] = field(
        default_factory=lambda: (
            ["*"]
            if os.getenv("CORS_ORIGINS", "").strip() == "*"
            else [
                origin.strip()
                for origin in os.getenv("CORS_ORIGINS", "http://localhost:3000 http://localhost:8501").split()
                if origin.strip()
            ]
        )
    )
    api_key: str = field(default_factory=lambda: os.getenv("API_KEY", ""))
    # Human identity (ADR-0012). ``dev`` accepts the development-only
    # ``X-User-ID`` header; ``iap`` requires a verified IAP signed assertion.
    # Anything unrecognised is treated as ``iap`` so a typo fails closed.
    auth_mode: str = field(default_factory=lambda: _auth_mode())
    # The signed-header audience IAP stamps into the assertion. On staging this
    # is the UI Cloud Run service's IAP audience; the UI server forwards the
    # user's assertion to the private API.
    iap_audience: str = field(default_factory=lambda: os.getenv("IAP_AUDIENCE", "").strip())
    # ADR-0016: a private-API machine caller (a Cloud Run IAM-authenticated
    # service with no IAP assertion) is a viewer by default; its only mutating
    # access is the explicit MACHINE_ALLOWED_ROUTES set. It is never a human and
    # can never perform a human-decision route. Admin is not a permitted value.
    machine_role: str = field(
        default_factory=lambda: _machine_role(os.getenv("AUTH_MACHINE_ROLE", "viewer"))
    )
    # Read-only canonical projection router. Off by default: every
    # /api/canonical/* route returns 404 unless this is enabled (ADR-0005).
    canonical_api_enabled: bool = field(
        default_factory=lambda: (
            os.getenv("CANONICAL_API_ENABLED", "").strip().lower()
            in {"1", "true", "yes", "on"}
        )
    )

    @property
    def auth_configured(self) -> bool:
        """Whether a real API key is installed.

        Empty and the public Terraform placeholder both mean "no key". A gated
        router must fail closed (503) rather than compare against either.
        """
        return bool(self.api_key) and self.api_key != API_KEY_PLACEHOLDER

    @property
    def requires_auth(self) -> bool:
        """Whether API key authentication is required."""
        return self.auth_configured


_config: APIConfig | None = None


def get_api_config() -> APIConfig:
    """Get API configuration singleton."""
    global _config
    if _config is None:
        _config = APIConfig()
    return _config


def reset_api_config() -> None:
    """Reset config singleton (for testing)."""
    global _config
    _config = None
