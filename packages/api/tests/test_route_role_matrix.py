"""The route × role matrix is generated from the FastAPI app (ADR-0016).

If a mutating route is added without a rule in ``ROUTE_ROLES`` these tests fail,
so a new endpoint cannot ship unprotected. The matrix is evaluated through the
same function the global dependency uses.
"""

from __future__ import annotations

import pytest
from agentic_kg_api.authorisation import (
    IDENTITY_ONLY_ROUTES,
    PUBLIC_ROUTES,
    ROUTE_ROLES,
    Actor,
    assert_actor_allowed,
    required_role,
)
from agentic_kg_api.main import app

_READ_METHODS = {"GET", "HEAD", "OPTIONS"}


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
    return routes


def test_no_stale_rules():
    real = _all_routes()
    stale = [key for key in ROUTE_ROLES if key not in real]
    assert stale == [], f"ROUTE_ROLES names routes the app does not have: {stale}"


def test_admin_and_identity_routes_are_classified():
    assert ("GET", "/api/admin/users") in ROUTE_ROLES
    assert ROUTE_ROLES[("GET", "/api/admin/users")] == "admin"
    assert ("POST", "/api/access-requests") in IDENTITY_ONLY_ROUTES
    assert ("GET", "/api/me") in IDENTITY_ONLY_ROUTES
    assert ("GET", "/health") in PUBLIC_ROUTES


def _status(actor, method: str, path: str) -> int:
    try:
        assert_actor_allowed(actor, method, path)
    except Exception as exc:  # HTTPException
        return getattr(exc, "status_code", 500)
    return 200


@pytest.mark.parametrize("role", ["viewer", "reviewer", "admin"])
def test_every_route_matches_its_required_role(role):
    actor = Actor(email=f"{role}@vt.edu", role=role)
    rank = {"viewer": 1, "reviewer": 2, "admin": 3}
    for (method, path), required in ROUTE_ROLES.items():
        status = _status(actor, method, path)
        if rank[role] >= rank[required]:
            assert status == 200, f"{role} should be allowed on {method} {path}"
        else:
            assert status == 403, f"{role} should be refused on {method} {path}"


def test_unauthorised_identity_is_always_403_not_authorised():
    actor = Actor(email="nobody@vt.edu", role="none", status="none", authorised=False)
    for method, path in ROUTE_ROLES:
        try:
            assert_actor_allowed(actor, method, path)
        except Exception as exc:
            assert exc.status_code == 403
            assert exc.detail["code"] == "not_authorised"
        else:  # pragma: no cover - only on a rule regression
            pytest.fail(f"unauthorised actor was allowed on {method} {path}")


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


def test_reads_default_to_viewer():
    assert required_role("GET", "/api/problems") == "viewer"
    assert required_role("GET", "/api/already-known") == "viewer"


def test_unknown_mutation_fails_closed():
    assert required_role("POST", "/api/not-a-real-route") is None
    actor = Actor(email="admin@vt.edu", role="admin")
    assert _status(actor, "POST", "/api/not-a-real-route") == 403
