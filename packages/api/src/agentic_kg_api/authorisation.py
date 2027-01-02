"""Server-side authorisation for the in-app user store (ADR-0016).

IAP authenticates a request (ADR-0012); this module decides whether the
authenticated principal may perform it. It is deliberately one place:

* :func:`resolve_actor` turns the request's identity into an :class:`Actor`
  (a verified IAP email with its stored role, a dev admin, or a trusted machine
  caller) and fails closed on a store error.
* :data:`ROUTE_ROLES` is the explicit role rule for every mutating route, the
  admin reads and the WebSocket routes (classified under the synthetic
  ``WEBSOCKET`` method). A test enumerates the FastAPI app and fails if a route
  has no rule, so a new mutating or WebSocket route cannot ship unprotected.
* :func:`enforce_authorisation` is installed as an application dependency, so
  the check runs for every HTTP route and WebSocket handshake even when the
  endpoint forgot a ``Depends``. A refused WebSocket is closed with the
  policy-violation code 1008, never a handshake 500.

Reads are ``viewer``. ``AUTH_MODE=dev`` keeps working: a request with no
identity is left alone (local/tests), and ``X-User-ID`` maps to a dev admin.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass
from typing import Optional

from agentic_kg.app_users import (
    ROLE_RANK,
    UserStore,
    UserStoreUnavailable,
    normalise_email,
    role_at_least,
)
from fastapi import Header, HTTPException, Request
from starlette.exceptions import WebSocketException
from starlette.requests import HTTPConnection
from starlette.status import WS_1008_POLICY_VIOLATION

from agentic_kg_api.config import AUTH_MODE_DEV, get_api_config
from agentic_kg_api.iap import IapAuthError, verify_iap_jwt

logger = logging.getLogger(__name__)

#: Headers the UI proxy sets so a browser can never be mistaken for a machine
#: caller: a UI request that lost its IAP assertion fails closed (401) instead
#: of being trusted as the UI service account.
UI_CALLER_HEADER = "x-agentic-kg-caller"
UI_CALLER_VALUE = "ui"

#: Routes that need no authorisation beyond the transport (Cloud Run IAM /
#: IAP). The API-key route is gated by ``require_api_key`` separately.
PUBLIC_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/health"),
        ("GET", "/ready"),
        ("GET", "/"),
        ("GET", "/openapi.json"),
        ("GET", "/docs"),
        ("GET", "/docs/oauth2-redirect"),
        ("GET", "/redoc"),
        ("GET", "/api/auth/check"),
        ("HEAD", "/health"),
        ("HEAD", "/ready"),
        ("HEAD", "/"),
    }
)

#: A verified identity may use these even with no active AppUser, so it can see
#: who it is and ask for access.
IDENTITY_ONLY_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("GET", "/api/me"),
        ("GET", "/api/auth/me"),
        ("GET", "/api/access-requests/mine"),
        ("POST", "/api/access-requests"),
    }
)

_ADMIN = "admin"
_REVIEWER = "reviewer"
_VIEWER = "viewer"

#: Synthetic method used to classify WebSocket route templates in
#: :data:`ROUTE_ROLES`. A WebSocket handshake carries no HTTP method, so it gets
#: its own key; leaving a WebSocket route out of the table fails closed.
WEBSOCKET_METHOD = "WEBSOCKET"

#: Methods that only read state. A machine caller may use these without being
#: listed in :data:`MACHINE_ALLOWED_ROUTES`, which exists for mutations.
_READ_METHODS = frozenset({"GET", "HEAD", WEBSOCKET_METHOD})


@dataclass(frozen=True)
class RouteRule:
    """One route's authorisation rule.

    ``human_required`` marks a route that records or applies a human decision
    (``decided_by``, review approve/resolve/assign, research gates, workflow
    checkpoint decisions, gate-step retries) or administers users. A machine
    caller (a service identity with no IAP assertion) is refused such a route
    with ``403 human_required`` whatever its role: approvals are human
    decisions (ADR-0012 / ADR-0016).
    """

    role: str
    human_required: bool


#: Every mutating route and every admin read, as (method, path template) -> the
#: rule. Reads default to viewer; this table is what makes a new mutating route
#: fail the coverage test until it is classified. ``human_required`` is a
#: required field, so a rule cannot be added without deciding it explicitly.
ROUTE_ROLES: dict[tuple[str, str], RouteRule] = {
    # Read-shaped POSTs.
    ("POST", "/api/search"): RouteRule(_VIEWER, human_required=False),
    # Extraction / ingestion / content edits.
    ("POST", "/api/extract"): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/extract/batch"): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/ingest"): RouteRule(_REVIEWER, human_required=False),
    ("PUT", "/api/problems/{problem_id}"): RouteRule(_REVIEWER, human_required=False),
    ("DELETE", "/api/problems/{problem_id}"): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/concepts"): RouteRule(_REVIEWER, human_required=False),
    (
        "POST",
        "/api/concepts/{concept_id}/link-problem",
    ): RouteRule(_REVIEWER, human_required=False),
    (
        "POST",
        "/api/concepts/{concept_id}/link-paper",
    ): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/methods"): RouteRule(_REVIEWER, human_required=False),
    (
        "POST",
        "/api/methods/{method_id}/link-paper",
    ): RouteRule(_REVIEWER, human_required=False),
    ("DELETE", "/api/methods/{method_id}"): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/models"): RouteRule(_REVIEWER, human_required=False),
    (
        "POST",
        "/api/models/{model_id}/link-paper",
    ): RouteRule(_REVIEWER, human_required=False),
    ("DELETE", "/api/models/{model_id}"): RouteRule(_REVIEWER, human_required=False),
    ("POST", "/api/topics/{topic_id}/assign"): RouteRule(
        _REVIEWER, human_required=False
    ),
    # Review / research gates: these record a human decision (decided_by).
    ("POST", "/api/review/{item_id}"): RouteRule(_REVIEWER, human_required=True),
    ("POST", "/api/reviews/{review_id}/assign"): RouteRule(
        _REVIEWER, human_required=True
    ),
    ("POST", "/api/reviews/{review_id}/unassign"): RouteRule(
        _REVIEWER, human_required=True
    ),
    ("POST", "/api/reviews/{review_id}/resolve"): RouteRule(
        _REVIEWER, human_required=True
    ),
    ("POST", "/api/research/gates/{cycle_id}/{workflow_run_id}"): RouteRule(
        _REVIEWER, human_required=True
    ),
    # Workflows (start / advance / retry / cancel).
    ("POST", "/api/agents/workflows"): RouteRule(_REVIEWER, human_required=False),
    (
        "POST",
        "/api/agents/workflows/{run_id}/checkpoints/{checkpoint_type}",
    ): RouteRule(_REVIEWER, human_required=True),
    # Both retries re-dispatch a step from an already-applied human decision.
    (
        "POST",
        "/api/agents/workflows/{run_id}/evaluation/retry",
    ): RouteRule(_REVIEWER, human_required=True),
    ("POST", "/api/agents/workflows/{run_id}/retry"): RouteRule(
        _REVIEWER, human_required=True
    ),
    ("DELETE", "/api/agents/workflows/{run_id}"): RouteRule(
        _REVIEWER, human_required=False
    ),
    # WebSocket streams (read-only): a viewer may watch workflow updates, and a
    # machine caller is trusted as a reader like it is for GET. The route must
    # be listed explicitly; an unclassified WebSocket route fails closed.
    (
        WEBSOCKET_METHOD,
        "/api/agents/ws/workflows/{run_id}",
    ): RouteRule(_VIEWER, human_required=False),
    # User management (admin) — human-only.
    ("GET", "/api/admin/users"): RouteRule(_ADMIN, human_required=True),
    ("POST", "/api/admin/users"): RouteRule(_ADMIN, human_required=True),
    ("PATCH", "/api/admin/users/{email}"): RouteRule(_ADMIN, human_required=True),
    ("GET", "/api/admin/access-requests"): RouteRule(_ADMIN, human_required=True),
    ("POST", "/api/admin/access-requests/{request_id}/approve"): RouteRule(
        _ADMIN, human_required=True
    ),
    ("POST", "/api/admin/access-requests/{request_id}/deny"): RouteRule(
        _ADMIN, human_required=True
    ),
}

#: The only mutating routes a machine caller may use. A machine caller is a
#: private-API service identity (Cloud Run ID token, no IAP assertion); it is
#: trusted at the infrastructure layer but is not a human. This is deliberately
#: an explicit route set, not a role: the default machine role is ``viewer`` and
#: every other mutating route is refused. Each entry is a call made today by a
#: machine path:
#:
#: * ``POST /api/search`` — ``scripts/smoke_test.py`` and the deployed API e2e
#:   suite (``packages/api/tests/e2e/test_api_endpoints.py``).
#: * ``POST /api/agents/workflows`` and ``DELETE /api/agents/workflows/{run_id}``
#:   — the deployed WebSocket e2e suite
#:   (``packages/api/tests/e2e/test_websocket.py``) starts and cancels a run.
#:
#: None of these records a human decision. The latency check, ``check_api_key``,
#: the nightly Job and the research-cycle Job call no mutating API route.
MACHINE_ALLOWED_ROUTES: frozenset[tuple[str, str]] = frozenset(
    {
        ("POST", "/api/search"),
        ("POST", "/api/agents/workflows"),
        ("DELETE", "/api/agents/workflows/{run_id}"),
    }
)


class CurrentUser(str):
    """The verified email, carrying its role (ADR-0016).

    A ``str`` subclass so every existing ``decided_by: str`` call site keeps
    working unchanged, while new code can read ``user.role``/``user.email``.
    """

    email: str
    role: str
    status: str
    machine: bool

    def __new__(
        cls,
        email: str,
        role: str = "viewer",
        status: str = "active",
        machine: bool = False,
    ) -> "CurrentUser":
        instance = super().__new__(cls, email)
        instance.email = email
        instance.role = role
        instance.status = status
        instance.machine = machine
        return instance


@dataclass(frozen=True)
class Actor:
    """A resolved request principal."""

    email: str
    role: str
    status: str = "active"
    authorised: bool = True
    machine: bool = False


# ---------------------------------------------------------------------------
# User-store dependency (overridable in tests)
# ---------------------------------------------------------------------------

_user_store: Optional[UserStore] = None


def get_user_store() -> UserStore:
    """The process-wide authorisation store."""
    global _user_store
    if _user_store is None:
        from agentic_kg.app_users import Neo4jUserStore
        from agentic_kg.knowledge_graph.repository import get_repository

        _user_store = Neo4jUserStore(get_repository())
    return _user_store


def set_user_store(store: UserStore) -> None:
    """Install a store (tests, or a deployment with another backend)."""
    global _user_store, _authorisation_bootstrapped
    _user_store = store
    # A new store is an unknown bootstrap state; recompute on the next request.
    _authorisation_bootstrapped = None


def reset_user_store() -> None:
    """Forget the store singleton (tests)."""
    global _user_store, _authorisation_bootstrapped
    _user_store = None
    _authorisation_bootstrapped = None


# ---------------------------------------------------------------------------
# Bootstrap state
# ---------------------------------------------------------------------------

#: Env vars that seed the store explicitly (Terraform ``APP_ADMIN_BOOTSTRAP`` /
#: ``APP_BOOTSTRAP_REVIEWERS``). When neither is set and the store is empty the
#: deployment is *not bootstrapped*.
BOOTSTRAP_ENV_VARS: tuple[str, ...] = (
    "APP_ADMIN_BOOTSTRAP",
    "APP_BOOTSTRAP_REVIEWERS",
)

#: ``None`` = unknown (compute from the store); ``True``/``False`` = reported by
#: the startup initializer or a test.
_authorisation_bootstrapped: Optional[bool] = None


def bootstrap_configured() -> bool:
    """Whether an explicit bootstrap source is configured in the environment."""
    return any((os.getenv(name) or "").strip() for name in BOOTSTRAP_ENV_VARS)


def set_authorisation_bootstrapped(value: bool) -> None:
    """Record whether authorisation is bootstrapped (startup initializer)."""
    global _authorisation_bootstrapped
    _authorisation_bootstrapped = value


def authorisation_bootstrapped() -> bool:
    """Whether any user exists or a bootstrap source is configured.

    Used in two places: the unauthorised-user path (so a code-before-env deploy
    fails as ``503 authorisation_not_bootstrapped``, a deploy problem, rather
    than a silent ``403`` lockout) and ``/ready``. Until the startup
    initializer reports, it is computed from the store; a positive answer is
    remembered so the common case costs one query.
    """
    global _authorisation_bootstrapped
    if _authorisation_bootstrapped is not None:
        return _authorisation_bootstrapped
    if bootstrap_configured():
        return True
    try:
        if get_user_store().list_users():
            _authorisation_bootstrapped = True
            return True
    except UserStoreUnavailable:
        # The store-down path answers 503 separately; do not also claim the
        # deployment is unbootstrapped.
        return True
    return False


# ---------------------------------------------------------------------------
# Actor resolution
# ---------------------------------------------------------------------------


def _request_user_store() -> UserStore:
    return get_user_store()


def _machine_role() -> str:
    role = (get_api_config().machine_role or "viewer").strip().lower()
    return role if role in ROLE_RANK else "viewer"


def resolve_actor(connection: HTTPConnection) -> Optional[Actor]:
    """Resolve the request principal, or ``None`` when there is no identity.

    Works for both HTTP requests and WebSocket handshakes (their headers are the
    handshake headers). Raises 503 when the user store is unreachable (never
    falls open) and lets :class:`IapAuthError` surface as 401 for an invalid
    assertion.
    """
    cached = getattr(connection.state, "actor", None)
    if getattr(connection.state, "actor_resolved", False):
        return cached

    config = get_api_config()

    if config.auth_mode == AUTH_MODE_DEV:
        # Local/dev: no identity is the historical public-behaviour fallback;
        # X-User-ID is a dev admin.
        header = connection.headers.get("X-User-ID")
        if header and header.strip():
            actor: Optional[Actor] = Actor(
                email=header.strip(), role="admin", status="active"
            )
        else:
            actor = None
        connection.state.actor = actor
        connection.state.actor_resolved = True
        return actor

    assertion = connection.headers.get(
        "x-goog-iap-jwt-assertion"
    ) or connection.headers.get("x-iap-jwt-assertion")

    if not assertion:
        caller = (connection.headers.get(UI_CALLER_HEADER) or "").strip().lower()
        if caller == UI_CALLER_VALUE:
            # The UI always forwards the assertion for a signed-in browser. A
            # missing assertion is a transport failure, not a machine caller.
            connection.state.actor = None
            connection.state.actor_resolved = True
            return None
        authorization = connection.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            # A private-API machine caller (Cloud Run IAM has already admitted
            # it). It is a service identity, never a human: it may only use the
            # explicit MACHINE_ALLOWED_ROUTES mutating set and is refused every
            # human-decision route. The role default is ``viewer``.
            actor = Actor(
                email="machine@internal",
                role=_machine_role(),
                status="active",
                machine=True,
            )
            connection.state.actor = actor
            connection.state.actor_resolved = True
            return actor
        connection.state.actor = None
        connection.state.actor_resolved = True
        return None

    if not config.iap_audience:
        raise HTTPException(status_code=503, detail="auth not configured")
    try:
        email = verify_iap_jwt(assertion, config.iap_audience)
    except IapAuthError:
        logger.info("rejected an invalid IAP assertion")
        raise HTTPException(status_code=401, detail="invalid IAP assertion")

    try:
        user = _request_user_store().get_user(email)
    except UserStoreUnavailable as exc:
        logger.error("user store unavailable: %s", exc)
        raise HTTPException(status_code=503, detail="user store unavailable")

    if user is None or user.status != "active":
        actor = Actor(
            email=email,
            role=user.role if user else "none",
            status=user.status if user else "none",
            authorised=False,
        )
    else:
        actor = Actor(email=email, role=user.role, status=user.status)
    connection.state.actor = actor
    connection.state.actor_resolved = True
    return actor


def _route_template(connection: HTTPConnection) -> str:
    route = connection.scope.get("route")
    template = getattr(route, "path", None)
    return template or connection.url.path


def route_rule(method: str, template: str) -> Optional[RouteRule]:
    """The rule for a classified route, or ``None`` (public/unclassified)."""
    return ROUTE_ROLES.get((method.upper(), template))


def human_required(method: str, template: str) -> bool:
    """Whether a route records or applies a human decision."""
    rule = route_rule(method, template)
    return bool(rule and rule.human_required)


def required_role(method: str, template: str) -> Optional[str]:
    """The minimum role for a route, ``"identity"``, or ``None`` (public)."""
    key = (method.upper(), template)
    if key in PUBLIC_ROUTES:
        return None
    if key in IDENTITY_ONLY_ROUTES:
        return "identity"
    rule = ROUTE_ROLES.get(key)
    if rule is not None:
        return rule.role
    if method.upper() in {"GET", "HEAD"}:
        return _VIEWER
    # An unclassified mutating route fails closed.
    return None


def _deny(status_code: int, detail: dict) -> HTTPException:
    return HTTPException(status_code=status_code, detail=detail)


def assert_actor_allowed(actor: Optional[Actor], method: str, template: str) -> None:
    """Raise the right HTTP error if ``actor`` may not use this route."""
    config = get_api_config()

    need = required_role(method, template)
    if need is None:
        if (method.upper(), template) in PUBLIC_ROUTES:
            # Probes, docs and the API-key check never need an identity.
            return
        # Unclassified mutating route: fail closed.
        raise _deny(
            403,
            {"code": "not_authorised", "message": "route has no authorisation rule"},
        )

    if actor is None:
        if config.auth_mode == AUTH_MODE_DEV:
            # Preserve the local/test behaviour: reads and un-authenticated dev
            # calls are unaffected; a route that needs an identity still checks
            # it through ``current_user``.
            return
        raise HTTPException(status_code=401, detail="IAP authentication required")

    if need == "identity":
        return

    key = (method.upper(), template)

    if actor.machine:
        # A machine caller is never a human. A human-decision route is refused
        # whatever its role (ADR-0012/ADR-0016), and the only mutating routes it
        # may use are the explicit, reviewed MACHINE_ALLOWED_ROUTES set.
        if human_required(method, template):
            raise _deny(
                403,
                {
                    "code": "human_required",
                    "message": (
                        "this action records or applies a human decision; "
                        "a machine caller may not perform it"
                    ),
                },
            )
        if method.upper() not in _READ_METHODS:
            if key not in MACHINE_ALLOWED_ROUTES:
                raise _deny(
                    403,
                    {
                        "code": "forbidden",
                        "message": (
                            f"machine caller may not perform this action "
                            f"({method.upper()} {template})"
                        ),
                        "required_role": need,
                    },
                )
            # An allowlisted mutation is permitted regardless of the configured
            # role: the set, not a role, is the grant.
            return

    if not actor.authorised:
        if not actor.machine and not authorisation_bootstrapped():
            # Code deployed before the bootstrap env apply: the store is empty
            # and no bootstrap source exists. A 503 names a deploy problem
            # instead of silently refusing every real user with 403. The single
            # operator-facing ERROR line is logged once at startup.
            raise _deny(
                503,
                {
                    "code": "authorisation_not_bootstrapped",
                    "message": (
                        "authorisation is not bootstrapped; the deployment is "
                        "missing its bootstrap users"
                    ),
                },
            )
        raise _deny(
            403,
            {
                "code": "not_authorised",
                "message": "this account is not authorised; request access",
            },
        )

    if not role_at_least(actor.role, need):
        raise _deny(
            403,
            {
                "code": "forbidden",
                "message": f"role {actor.role!r} cannot perform this action",
                "required_role": need,
            },
        )


def _denial_reason(exc: HTTPException) -> str:
    """A short WebSocket close reason for a refused handshake."""
    detail = exc.detail
    if isinstance(detail, dict):
        reason = str(detail.get("code") or detail.get("message") or detail)
    else:
        reason = str(detail or "")
    # RFC 6455 caps a close reason at 123 UTF-8 bytes.
    return reason.encode("utf-8")[:120].decode("utf-8", errors="ignore")


def _enforce_websocket_authorisation(websocket: HTTPConnection) -> None:
    """Authorise a WebSocket handshake, closing with 1008 on refusal.

    A refused handshake must never surface as an unhandled dependency error
    (HTTP 500). Any authorisation failure -- missing/invalid identity, an
    unauthorised account, a role shortfall, an unclassified route or a store
    outage -- becomes a policy-violation close (1008).
    """
    template = _route_template(websocket)
    try:
        actor = resolve_actor(websocket)
        assert_actor_allowed(actor, WEBSOCKET_METHOD, template)
    except HTTPException as exc:
        reason = _denial_reason(exc)
        logger.info(
            "refused WebSocket connection (%s): %s",
            template,
            reason,
        )
        raise WebSocketException(
            code=WS_1008_POLICY_VIOLATION,
            reason=reason,
        ) from exc


async def enforce_authorisation(connection: HTTPConnection) -> None:
    """Application-level dependency: authorise every HTTP and WebSocket route."""
    if connection.scope.get("type") == "websocket":
        _enforce_websocket_authorisation(connection)
        return
    method = connection.scope.get("method", "")
    if method == "OPTIONS":
        return
    template = _route_template(connection)
    if (method.upper(), template) in PUBLIC_ROUTES:
        # Probes, docs and the API-key check must never touch the user store.
        return
    actor = resolve_actor(connection)
    assert_actor_allowed(actor, method, template)


def current_user(
    request: Request = None,  # type: ignore[assignment]
    x_user_id: Optional[str] = Header(default=None, alias="X-User-ID"),
    iap_assertion: Optional[str] = Header(
        default=None, alias="x-goog-iap-jwt-assertion"
    ),
    iap_assertion_alias: Optional[str] = Header(
        default=None, alias="x-iap-jwt-assertion"
    ),
) -> CurrentUser:
    """Return the verified human identity and role (ADR-0012/ADR-0016).

    When FastAPI supplies a ``Request`` the resolved actor is reused (the global
    authorisation dependency caches it). The header arguments remain so the
    function is still callable directly by unit tests.
    """
    if request is not None:
        actor = resolve_actor(request)
        if actor is None:
            config = get_api_config()
            if config.auth_mode == AUTH_MODE_DEV and x_user_id and x_user_id.strip():
                return CurrentUser(x_user_id.strip(), "admin", "active")
            raise HTTPException(
                status_code=401, detail="no verified identity"
            )
        if not actor.authorised:
            raise _deny(
                403,
                {
                    "code": "not_authorised",
                    "message": "this account is not authorised; request access",
                },
            )
        return CurrentUser(actor.email, actor.role, actor.status, actor.machine)

    # Direct-call path (unit tests): verify the identity only. The role is not
    # resolved without a request/user-store context; the global dependency is
    # what enforces roles for real requests.
    config = get_api_config()
    if config.auth_mode == AUTH_MODE_DEV:
        if not x_user_id or not x_user_id.strip():
            raise HTTPException(
                status_code=401,
                detail="no verified identity (dev mode requires X-User-ID)",
            )
        return CurrentUser(x_user_id.strip(), "admin", "active")

    if not config.iap_audience:
        raise HTTPException(status_code=503, detail="auth not configured")
    assertion = iap_assertion or iap_assertion_alias
    if not assertion:
        raise HTTPException(status_code=401, detail="IAP authentication required")
    try:
        email = verify_iap_jwt(assertion, config.iap_audience)
    except IapAuthError:
        logger.info("rejected an invalid IAP assertion")
        raise HTTPException(status_code=401, detail="invalid IAP assertion")
    return CurrentUser(normalise_email(email), "viewer", "active")


def require_role(minimum: str):
    """A dependency factory that requires at least ``minimum``."""

    def _dependency(request: Request) -> Actor:
        actor = resolve_actor(request)
        if actor is None:
            raise HTTPException(status_code=401, detail="no verified identity")
        if not actor.authorised:
            raise _deny(
                403,
                {
                    "code": "not_authorised",
                    "message": "this account is not authorised; request access",
                },
            )
        if not role_at_least(actor.role, minimum):
            raise _deny(
                403,
                {
                    "code": "forbidden",
                    "message": f"role {actor.role!r} requires {minimum!r}",
                    "required_role": minimum,
                },
            )
        return actor

    return _dependency


__all__ = [
    "Actor",
    "BOOTSTRAP_ENV_VARS",
    "CurrentUser",
    "IDENTITY_ONLY_ROUTES",
    "MACHINE_ALLOWED_ROUTES",
    "PUBLIC_ROUTES",
    "ROUTE_ROLES",
    "RouteRule",
    "assert_actor_allowed",
    "authorisation_bootstrapped",
    "bootstrap_configured",
    "current_user",
    "enforce_authorisation",
    "get_user_store",
    "human_required",
    "require_role",
    "required_role",
    "reset_user_store",
    "resolve_actor",
    "route_rule",
    "set_authorisation_bootstrapped",
    "set_user_store",
    "UI_CALLER_HEADER",
    "UI_CALLER_VALUE",
    "WEBSOCKET_METHOD",
]
