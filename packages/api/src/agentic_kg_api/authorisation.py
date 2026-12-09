"""Server-side authorisation for the in-app user store (ADR-0016).

IAP authenticates a request (ADR-0012); this module decides whether the
authenticated principal may perform it. It is deliberately one place:

* :func:`resolve_actor` turns the request's identity into an :class:`Actor`
  (a verified IAP email with its stored role, a dev admin, or a trusted machine
  caller) and fails closed on a store error.
* :data:`ROUTE_ROLES` is the explicit role rule for every mutating route and for
  the admin reads. A test enumerates the FastAPI app and fails if a route has no
  rule, so a new mutating route cannot ship unprotected.
* :func:`enforce_authorisation` is installed as an application dependency, so
  the check runs for every HTTP route even when the endpoint forgot a
  ``Depends``.

Reads are ``viewer``. ``AUTH_MODE=dev`` keeps working: a request with no
identity is left alone (local/tests), and ``X-User-ID`` maps to a dev admin.
"""

from __future__ import annotations

import logging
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

#: Every mutating route and every admin read, as (method, path template) -> the
#: minimum role. Reads default to viewer; this table is what makes a new
#: mutating route fail the coverage test until it is classified.
ROUTE_ROLES: dict[tuple[str, str], str] = {
    # Read-shaped POSTs.
    ("POST", "/api/search"): _VIEWER,
    # Extraction / ingestion / content edits.
    ("POST", "/api/extract"): _REVIEWER,
    ("POST", "/api/extract/batch"): _REVIEWER,
    ("POST", "/api/ingest"): _REVIEWER,
    ("PUT", "/api/problems/{problem_id}"): _REVIEWER,
    ("DELETE", "/api/problems/{problem_id}"): _REVIEWER,
    ("POST", "/api/concepts"): _REVIEWER,
    ("POST", "/api/concepts/{concept_id}/link-problem"): _REVIEWER,
    ("POST", "/api/concepts/{concept_id}/link-paper"): _REVIEWER,
    ("POST", "/api/methods"): _REVIEWER,
    ("POST", "/api/methods/{method_id}/link-paper"): _REVIEWER,
    ("DELETE", "/api/methods/{method_id}"): _REVIEWER,
    ("POST", "/api/models"): _REVIEWER,
    ("POST", "/api/models/{model_id}/link-paper"): _REVIEWER,
    ("DELETE", "/api/models/{model_id}"): _REVIEWER,
    ("POST", "/api/topics/{topic_id}/assign"): _REVIEWER,
    # Review / research gates.
    ("POST", "/api/review/{item_id}"): _REVIEWER,
    ("POST", "/api/reviews/{review_id}/assign"): _REVIEWER,
    ("POST", "/api/reviews/{review_id}/unassign"): _REVIEWER,
    ("POST", "/api/reviews/{review_id}/resolve"): _REVIEWER,
    ("POST", "/api/research/gates/{cycle_id}/{workflow_run_id}"): _REVIEWER,
    # Workflows (start / advance / retry / cancel).
    ("POST", "/api/agents/workflows"): _REVIEWER,
    (
        "POST",
        "/api/agents/workflows/{run_id}/checkpoints/{checkpoint_type}",
    ): _REVIEWER,
    ("POST", "/api/agents/workflows/{run_id}/evaluation/retry"): _REVIEWER,
    ("POST", "/api/agents/workflows/{run_id}/retry"): _REVIEWER,
    ("DELETE", "/api/agents/workflows/{run_id}"): _REVIEWER,
    # User management (admin).
    ("GET", "/api/admin/users"): _ADMIN,
    ("POST", "/api/admin/users"): _ADMIN,
    ("PATCH", "/api/admin/users/{email}"): _ADMIN,
    ("GET", "/api/admin/access-requests"): _ADMIN,
    ("POST", "/api/admin/access-requests/{request_id}/approve"): _ADMIN,
    ("POST", "/api/admin/access-requests/{request_id}/deny"): _ADMIN,
}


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
    global _user_store
    _user_store = store


def reset_user_store() -> None:
    """Forget the store singleton (tests)."""
    global _user_store
    _user_store = None


# ---------------------------------------------------------------------------
# Actor resolution
# ---------------------------------------------------------------------------


def _request_user_store() -> UserStore:
    return get_user_store()


def _machine_role() -> str:
    role = (get_api_config().machine_role or "reviewer").strip().lower()
    return role if role in ROLE_RANK else "reviewer"


def resolve_actor(request: Request) -> Optional[Actor]:
    """Resolve the request principal, or ``None`` when there is no identity.

    Raises 503 when the user store is unreachable (never falls open) and lets
    :class:`IapAuthError` surface as 401 for an invalid assertion.
    """
    cached = getattr(request.state, "actor", None)
    if getattr(request.state, "actor_resolved", False):
        return cached

    config = get_api_config()

    if config.auth_mode == AUTH_MODE_DEV:
        # Local/dev: no identity is the historical public-behaviour fallback;
        # X-User-ID is a dev admin.
        header = request.headers.get("X-User-ID")
        if header and header.strip():
            actor: Optional[Actor] = Actor(
                email=header.strip(), role="admin", status="active"
            )
        else:
            actor = None
        request.state.actor = actor
        request.state.actor_resolved = True
        return actor

    assertion = request.headers.get("x-goog-iap-jwt-assertion") or request.headers.get(
        "x-iap-jwt-assertion"
    )

    if not assertion:
        caller = (request.headers.get(UI_CALLER_HEADER) or "").strip().lower()
        if caller == UI_CALLER_VALUE:
            # The UI always forwards the assertion for a signed-in browser. A
            # missing assertion is a transport failure, not a machine caller.
            request.state.actor = None
            request.state.actor_resolved = True
            return None
        authorization = request.headers.get("authorization") or ""
        if authorization.lower().startswith("bearer "):
            # A private-API machine caller (Cloud Run IAM has already admitted
            # it). It is a service identity, never a human, so it never gets
            # user management; see AUTH_MACHINE_ROLE.
            actor = Actor(
                email="machine@internal",
                role=_machine_role(),
                status="active",
                machine=True,
            )
            request.state.actor = actor
            request.state.actor_resolved = True
            return actor
        request.state.actor = None
        request.state.actor_resolved = True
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
    request.state.actor = actor
    request.state.actor_resolved = True
    return actor


def _route_template(request: Request) -> str:
    route = request.scope.get("route")
    template = getattr(route, "path", None)
    return template or request.url.path


def required_role(method: str, template: str) -> Optional[str]:
    """The minimum role for a route, ``"identity"``, or ``None`` (public)."""
    key = (method.upper(), template)
    if key in PUBLIC_ROUTES:
        return None
    if key in IDENTITY_ONLY_ROUTES:
        return "identity"
    if key in ROUTE_ROLES:
        return ROUTE_ROLES[key]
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

    if not actor.authorised:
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


async def enforce_authorisation(request: Request) -> None:
    """Application-level dependency: authorise every HTTP request."""
    if request.method == "OPTIONS":
        return
    template = _route_template(request)
    if (request.method.upper(), template) in PUBLIC_ROUTES:
        # Probes, docs and the API-key check must never touch the user store.
        return
    actor = resolve_actor(request)
    assert_actor_allowed(actor, request.method, template)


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
    "CurrentUser",
    "IDENTITY_ONLY_ROUTES",
    "PUBLIC_ROUTES",
    "ROUTE_ROLES",
    "assert_actor_allowed",
    "current_user",
    "enforce_authorisation",
    "get_user_store",
    "require_role",
    "required_role",
    "reset_user_store",
    "resolve_actor",
    "set_user_store",
    "UI_CALLER_HEADER",
    "UI_CALLER_VALUE",
]
