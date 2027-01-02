"""The route × role matrix is generated from the FastAPI app (ADR-0016).

If a mutating route is added without a rule in ``ROUTE_ROLES`` these tests fail,
so a new endpoint cannot ship unprotected. The matrix is evaluated through the
same function the global dependency uses.

The table also carries an explicit ``human_required`` marker. A machine caller
(a service identity with no IAP assertion) must be refused every human-decision
route with ``403 human_required`` whatever its role, and may only use the
reviewed ``MACHINE_ALLOWED_ROUTES`` mutating set.
"""

from __future__ import annotations

import pytest
from agentic_kg_api.authorisation import (
    IDENTITY_ONLY_ROUTES,
    MACHINE_ALLOWED_ROUTES,
    PUBLIC_ROUTES,
    ROUTE_ROLES,
    WEBSOCKET_METHOD,
    Actor,
    RouteRule,
    assert_actor_allowed,
    human_required,
    required_role,
    reset_user_store,
    set_authorisation_bootstrapped,
)
from agentic_kg_api.main import app
from starlette.routing import WebSocketRoute

_READ_METHODS = {"GET", "HEAD", "OPTIONS"}

#: Routes that record or apply a human decision, or administer users. This is
#: pinned literally so a future edit cannot quietly drop one.
_HUMAN_REQUIRED_ROUTES = {
    ("POST", "/api/review/{item_id}"),
    ("POST", "/api/reviews/{review_id}/assign"),
    ("POST", "/api/reviews/{review_id}/unassign"),
    ("POST", "/api/reviews/{review_id}/resolve"),
    ("POST", "/api/research/gates/{cycle_id}/{workflow_run_id}"),
    ("POST", "/api/agents/workflows/{run_id}/checkpoints/{checkpoint_type}"),
    ("POST", "/api/agents/workflows/{run_id}/evaluation/retry"),
    ("POST", "/api/agents/workflows/{run_id}/retry"),
    ("GET", "/api/admin/users"),
    ("POST", "/api/admin/users"),
    ("PATCH", "/api/admin/users/{email}"),
    ("GET", "/api/admin/access-requests"),
    ("POST", "/api/admin/access-requests/{request_id}/approve"),
    ("POST", "/api/admin/access-requests/{request_id}/deny"),
}


def _routes() -> set[tuple[str, str]]:
    """Every mutating HTTP route, from the OpenAPI schema.

    Reading the generated schema avoids depending on FastAPI's internal route
    container (which changes between releases) while still failing when a new
    mutating endpoint is added without a rule.
    """
    routes: set[tuple[str, str]] = set()
    schema = app.openapi()
    for path, operations in schema.get("paths", {}).items():
        for method in operations:
            upper = method.upper()
            if upper in _READ_METHODS:
                continue
            routes.add((upper, path))
    return routes


def _iter_routes(routes, prefix: str = ""):
    """Walk FastAPI routes, descending into included routers with their prefix."""
    for route in routes:
        original = getattr(route, "original_router", None)
        if original is not None:
            context = getattr(route, "include_context", None)
            child_prefix = prefix + (getattr(context, "prefix", "") or "")
            yield from _iter_routes(original.routes, child_prefix)
            continue
        path = getattr(route, "path", None)
        if path is not None:
            yield prefix + path, route


def _websocket_routes() -> set[tuple[str, str]]:
    """Every WebSocket route, keyed under the synthetic ``WEBSOCKET`` method.

    WebSocket routes never appear in the OpenAPI schema, so they are enumerated
    from the app's route tree; a new handler without a rule fails the coverage
    test below.
    """
    return {
        (WEBSOCKET_METHOD, path)
        for path, route in _iter_routes(app.routes)
        if isinstance(route, WebSocketRoute)
    }


def test_every_mutating_route_has_a_role_rule():
    missing = [
        (method, path)
        for method, path in sorted(_routes())
        if (method, path) not in ROUTE_ROLES
        and (method, path) not in PUBLIC_ROUTES
        and (method, path) not in IDENTITY_ONLY_ROUTES
    ]
    assert missing == [], (
        "Add each mutating route to ROUTE_ROLES (or the identity/public sets):\n"
        + "\n".join(f"  {method} {path}" for method, path in missing)
    )


def _all_routes() -> set[tuple[str, str]]:
    routes: set[tuple[str, str]] = set()
    for path, operations in app.openapi().get("paths", {}).items():
        for method in operations:
            routes.add((method.upper(), path))
    routes |= _websocket_routes()
    return routes


def test_every_websocket_route_has_a_role_rule():
    missing = sorted(key for key in _websocket_routes() if key not in ROUTE_ROLES)
    assert missing == [], (
        "Add each WebSocket route to ROUTE_ROLES (under the WEBSOCKET method):\n"
        + "\n".join(f"  {method} {path}" for method, path in missing)
    )


def test_websocket_routes_are_explicit_viewer_reads():
    websocket_routes = _websocket_routes()
    assert (WEBSOCKET_METHOD, "/api/agents/ws/workflows/{run_id}") in websocket_routes
    for key in websocket_routes:
        rule = ROUTE_ROLES[key]
        assert rule.role == "viewer", key
        assert rule.human_required is False, key
        assert required_role(*key) == "viewer", key
    for role in ["viewer", "reviewer", "admin"]:
        actor = Actor(email=f"{role}@vt.edu", role=role)
        for method, path in websocket_routes:
            assert _status(actor, method, path) == 200, (role, method, path)
    for method, path in websocket_routes:
        assert _status(_machine("viewer"), method, path) == 200, (method, path)


def test_no_stale_rules():
    real = _all_routes()
    stale = [key for key in ROUTE_ROLES if key not in real]
    assert stale == [], f"ROUTE_ROLES names routes the app does not have: {stale}"


def test_every_rule_declares_human_required_explicitly():
    """A rule cannot be added without deciding ``human_required``."""
    for key, rule in ROUTE_ROLES.items():
        assert isinstance(rule, RouteRule), key
        assert isinstance(rule.human_required, bool), key
        assert isinstance(rule.role, str) and rule.role, key


def test_human_required_routes_are_the_decision_routes():
    assert _HUMAN_REQUIRED_ROUTES <= set(ROUTE_ROLES)
    assert {key for key, rule in ROUTE_ROLES.items() if rule.human_required} == (
        _HUMAN_REQUIRED_ROUTES
    )
    for method, path in _HUMAN_REQUIRED_ROUTES:
        assert human_required(method, path) is True


def test_admin_and_identity_routes_are_classified():
    assert ("GET", "/api/admin/users") in ROUTE_ROLES
    assert ROUTE_ROLES[("GET", "/api/admin/users")].role == "admin"
    assert ROUTE_ROLES[("GET", "/api/admin/users")].human_required is True
    assert ("POST", "/api/access-requests") in IDENTITY_ONLY_ROUTES
    assert ("GET", "/api/me") in IDENTITY_ONLY_ROUTES
    assert ("GET", "/health") in PUBLIC_ROUTES


def _status(actor, method: str, path: str) -> int:
    try:
        assert_actor_allowed(actor, method, path)
    except Exception as exc:  # HTTPException
        return getattr(exc, "status_code", 500)
    return 200


def _denial(actor, method: str, path: str):
    try:
        assert_actor_allowed(actor, method, path)
    except Exception as exc:  # HTTPException
        return exc
    raise AssertionError(f"{method} {path} was allowed but should have been denied")


@pytest.mark.parametrize("role", ["viewer", "reviewer", "admin"])
def test_every_route_matches_its_required_role(role):
    actor = Actor(email=f"{role}@vt.edu", role=role)
    rank = {"viewer": 1, "reviewer": 2, "admin": 3}
    for (method, path), rule in ROUTE_ROLES.items():
        status = _status(actor, method, path)
        if rank[role] >= rank[rule.role]:
            assert status == 200, f"{role} should be allowed on {method} {path}"
        else:
            assert status == 403, f"{role} should be refused on {method} {path}"


def test_unauthorised_identity_is_always_403_not_authorised():
    # A bootstrapped deployment (users exist) refuses an unknown identity with
    # 403; the not-bootstrapped 503 path is covered in test_app_users_api.
    set_authorisation_bootstrapped(True)
    actor = Actor(email="nobody@vt.edu", role="none", status="none", authorised=False)
    try:
        for method, path in ROUTE_ROLES:
            try:
                assert_actor_allowed(actor, method, path)
            except Exception as exc:
                assert exc.status_code == 403
                assert exc.detail["code"] == "not_authorised"
            else:  # pragma: no cover - only on a rule regression
                pytest.fail(f"unauthorised actor was allowed on {method} {path}")
    finally:
        reset_user_store()


def test_anonymous_is_401_in_iap_mode(monkeypatch):
    from agentic_kg_api.config import reset_api_config

    monkeypatch.setenv("AUTH_MODE", "iap")
    monkeypatch.setenv("IAP_AUDIENCE", "/projects/1/locations/x/services/y")
    reset_api_config()
    try:
        for method, path in ROUTE_ROLES:
            assert _status(None, method, path) == 401
    finally:
        reset_api_config()


def _machine(role: str = "admin") -> Actor:
    """A machine caller with the *most* permissive role, to prove the marker
    alone refuses it (not the role check)."""
    return Actor(email="machine@internal", role=role, machine=True)


@pytest.mark.parametrize("role", ["viewer", "reviewer", "admin"])
def test_machine_is_refused_every_human_required_route(role):
    for method, path in _HUMAN_REQUIRED_ROUTES:
        exc = _denial(_machine(role), method, path)
        assert exc.status_code == 403, (method, path)
        assert exc.detail["code"] == "human_required", (method, path)
        assert exc.detail["code"] != "not_authorised"


def test_machine_may_only_use_allowlisted_mutating_routes():
    actor = _machine("viewer")
    for method, path in _routes():
        if (method, path) in PUBLIC_ROUTES:
            continue
        if (method, path) in IDENTITY_ONLY_ROUTES:
            continue
        if human_required(method, path):
            continue
        if (method, path) in MACHINE_ALLOWED_ROUTES:
            assert _status(actor, method, path) == 200, (method, path)
        else:
            assert _status(actor, method, path) == 403, (method, path)


def test_machine_allowed_routes_are_real_mutating_and_not_human():
    real = _routes()
    for key in MACHINE_ALLOWED_ROUTES:
        assert key in real, f"MACHINE_ALLOWED_ROUTES names an absent route: {key}"
        assert not human_required(*key), f"allowlisted route is human_required: {key}"
        assert key in ROUTE_ROLES, f"allowlisted route has no rule: {key}"


def test_reads_default_to_viewer():
    assert required_role("GET", "/api/problems") == "viewer"
    assert required_role("GET", "/api/already-known") == "viewer"


def test_unknown_mutation_fails_closed():
    assert required_role("POST", "/api/not-a-real-route") is None
    actor = Actor(email="admin@vt.edu", role="admin")
    assert _status(actor, "POST", "/api/not-a-real-route") == 403


def test_unknown_websocket_fails_closed():
    assert required_role(WEBSOCKET_METHOD, "/api/agents/ws/not-a-real-route") is None
    actor = Actor(email="admin@vt.edu", role="admin")
    assert _status(actor, WEBSOCKET_METHOD, "/api/agents/ws/not-a-real-route") == 403
