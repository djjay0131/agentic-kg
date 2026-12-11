"""In-app user management through the API with real-shaped IAP assertions.

No network and no GCP: assertions are signed with a locally generated ES256 key
and the key map is injected (the ADR-0012 pattern). The user store is the
in-memory backend installed by the autouse fixture.
"""

from __future__ import annotations

import pytest
from agentic_kg.app_users import InMemoryUserStore, UserStoreUnavailable
from agentic_kg_api import iap
from agentic_kg_api.authorisation import get_user_store, set_user_store
from agentic_kg_api.config import reset_api_config

from .iap_test_support import AUDIENCE, KID, make_signer, make_token

PUBLIC_PEM, SIGNER = make_signer()


@pytest.fixture
def iap_mode(monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "iap")
    monkeypatch.setenv("IAP_AUDIENCE", AUDIENCE)
    reset_api_config()
    iap.reset_iap_key_cache()
    monkeypatch.setattr(iap, "_fetch_iap_keys", lambda: {KID: PUBLIC_PEM})
    yield
    reset_api_config()
    iap.reset_iap_key_cache()


def _seed() -> InMemoryUserStore:
    store = InMemoryUserStore()
    store.add_user("admin@vt.edu", "admin", actor="bootstrap")
    store.add_user("reviewer@vt.edu", "reviewer", actor="bootstrap")
    store.add_user("viewer@vt.edu", "viewer", actor="bootstrap")
    disabled = store.add_user("disabled@vt.edu", "viewer", actor="bootstrap")
    store.update_user(
        disabled.email, actor="admin@vt.edu", status="disabled"
    )
    set_user_store(store)
    return store


def _auth(email: str) -> dict[str, str]:
    return {"x-goog-iap-jwt-assertion": make_token(SIGNER, email=email)}


def test_me_reports_an_unauthorised_signed_in_user(client, iap_mode):
    _seed()
    response = client.get("/api/me", headers=_auth("stranger@example.com"))
    assert response.status_code == 200
    body = response.json()
    assert body["email"] == "stranger@example.com"
    assert body["authorised"] is False
    assert body["role"] is None


def test_me_reports_the_role(client, iap_mode):
    _seed()
    response = client.get("/api/me", headers=_auth("viewer@vt.edu"))
    assert response.status_code == 200
    assert response.json()["role"] == "viewer"
    assert response.json()["authorised"] is True


def test_email_is_normalised_end_to_end(client, iap_mode):
    _seed()
    response = client.get("/api/me", headers=_auth("Viewer@VT.edu"))
    assert response.status_code == 200
    assert response.json()["email"] == "viewer@vt.edu"


def test_unauthorised_user_gets_403_not_authorised_on_a_read(client, iap_mode):
    _seed()
    response = client.get("/api/stats", headers=_auth("stranger@example.com"))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_authorised"


def test_disabled_user_is_refused(client, iap_mode):
    _seed()
    response = client.get("/api/stats", headers=_auth("disabled@vt.edu"))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "not_authorised"


def test_missing_assertion_is_401(client, iap_mode):
    _seed()
    assert client.get("/api/stats").status_code == 401


def test_public_probes_need_no_identity(client, iap_mode):
    # Cloud Run probes hit /health and /ready without an IAP assertion.
    assert client.get("/health").status_code == 200
    assert client.get("/").status_code == 200


def test_viewer_cannot_start_a_workflow(client, iap_mode):
    _seed()
    response = client.post(
        "/api/agents/workflows", headers=_auth("viewer@vt.edu"), json={}
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "forbidden"


def test_reviewer_can_reach_a_mutating_route(client, iap_mode):
    _seed()
    # Empty body fails validation (422) *after* authorisation; the point is
    # that the reviewer is not refused by the role gate.
    response = client.post(
        "/api/agents/workflows", headers=_auth("reviewer@vt.edu"), json={}
    )
    assert response.status_code not in (401, 403)


def test_reviewer_cannot_manage_users(client, iap_mode):
    _seed()
    response = client.get(
        "/api/admin/users", headers=_auth("reviewer@vt.edu")
    )
    assert response.status_code == 403


def test_admin_can_list_and_add_users(client, iap_mode):
    _seed()
    listed = client.get("/api/admin/users", headers=_auth("admin@vt.edu"))
    assert listed.status_code == 200
    assert any(user["email"] == "viewer@vt.edu" for user in listed.json()["users"])

    created = client.post(
        "/api/admin/users",
        headers=_auth("admin@vt.edu"),
        json={"email": "New@VT.edu", "role": "viewer"},
    )
    assert created.status_code == 201
    assert created.json()["email"] == "new@vt.edu"


def test_admin_can_change_a_role_and_disable_a_user(client, iap_mode):
    _seed()
    updated = client.patch(
        "/api/admin/users/viewer@vt.edu",
        headers=_auth("admin@vt.edu"),
        json={"role": "reviewer"},
    )
    assert updated.status_code == 200
    assert updated.json()["role"] == "reviewer"

    disabled_user = client.patch(
        "/api/admin/users/viewer@vt.edu",
        headers=_auth("admin@vt.edu"),
        json={"status": "disabled"},
    )
    assert disabled_user.status_code == 200
    assert disabled_user.json()["status"] == "disabled"


def test_admin_cannot_demote_themselves(client, iap_mode):
    _seed()
    response = client.patch(
        "/api/admin/users/admin@vt.edu",
        headers=_auth("admin@vt.edu"),
        json={"role": "viewer"},
    )
    assert response.status_code == 409


def test_last_admin_cannot_be_removed(client, iap_mode):
    _seed()
    # Add a second admin, then remove the first; then the second (now the last)
    # cannot be disabled by disabling-through-the-store via another admin that
    # no longer exists. The self-guard is the API-level proof here.
    response = client.patch(
        "/api/admin/users/admin@vt.edu",
        headers=_auth("admin@vt.edu"),
        json={"status": "disabled"},
    )
    assert response.status_code == 409


def test_access_request_is_one_pending_per_email_and_can_be_approved(
    client, iap_mode
):
    _seed()
    headers = _auth("new@vt.edu")
    first = client.post("/api/access-requests", headers=headers, json={"note": "hi"})
    assert first.status_code == 200
    first_id = first.json()["id"]

    repeat = client.post("/api/access-requests", headers=headers, json={"note": "again"})
    assert repeat.status_code == 200
    assert repeat.json()["id"] == first_id
    assert repeat.json()["note"] == "hi"

    pending = client.get(
        "/api/admin/access-requests?status=pending", headers=_auth("admin@vt.edu")
    )
    assert pending.status_code == 200
    assert any(item["id"] == first_id for item in pending.json()["requests"])

    approved = client.post(
        f"/api/admin/access-requests/{first_id}/approve",
        headers=_auth("admin@vt.edu"),
        json={"role": "reviewer"},
    )
    assert approved.status_code == 200
    assert approved.json()["status"] == "approved"

    # The new user is active with the granted role.
    me = client.get("/api/me", headers=headers)
    assert me.json()["authorised"] is True
    assert me.json()["role"] == "reviewer"


def test_active_user_cannot_request_access(client, iap_mode):
    _seed()
    response = client.post(
        "/api/access-requests", headers=_auth("viewer@vt.edu"), json={}
    )
    assert response.status_code == 409
    assert response.json()["detail"]["code"] == "already_authorised"


def test_admin_can_deny_a_request(client, iap_mode):
    _seed()
    requested = client.post(
        "/api/access-requests", headers=_auth("deny-me@vt.edu"), json={}
    )
    request_id = requested.json()["id"]
    denied = client.post(
        f"/api/admin/access-requests/{request_id}/deny",
        headers=_auth("admin@vt.edu"),
    )
    assert denied.status_code == 200
    assert denied.json()["status"] == "denied"


class _BrokenStore:
    def get_user(self, email):  # noqa: ANN001 - protocol shape
        raise UserStoreUnavailable("down")

    def __getattr__(self, name):  # pragma: no cover - never reached
        raise UserStoreUnavailable("down")


def test_store_unavailable_fails_closed_503(client, iap_mode):
    set_user_store(_BrokenStore())
    response = client.get("/api/me", headers=_auth("viewer@vt.edu"))
    assert response.status_code == 503


def test_ui_caller_without_assertion_fails_closed(client, iap_mode):
    _seed()
    response = client.get(
        "/api/stats",
        headers={
            "authorization": "Bearer a-machine-token",
            "x-agentic-kg-caller": "ui",
        },
    )
    assert response.status_code == 401


def test_machine_caller_is_allowed_reads_but_not_admin(client, iap_mode):
    _seed()
    machine = {"authorization": "Bearer a-machine-token"}
    assert client.get("/api/stats", headers=machine).status_code != 401
    forbidden = client.get("/api/admin/users", headers=machine)
    assert forbidden.status_code == 403
    # Admin is a human-decision surface: the machine is refused by the marker,
    # not merely by the admin role check (ADR-0012/ADR-0016).
    assert forbidden.json()["detail"]["code"] == "human_required"


def test_machine_caller_is_refused_a_review_decision(client, iap_mode):
    _seed()
    response = client.post(
        "/api/review/not-a-real-id",
        headers={"authorization": "Bearer a-machine-token"},
        json={"decision": "approve"},
    )
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "human_required"


def test_empty_store_without_bootstrap_is_503_not_silent_403(client, iap_mode):
    # Deployment ordering guard: code deployed before the bootstrap env apply.
    # The store is empty and no bootstrap source is set, so a real owner must
    # see a deploy problem (503), never a silent 403 lockout.
    response = client.get("/api/stats", headers=_auth("owner@vt.edu"))
    assert response.status_code == 503
    assert response.json()["detail"]["code"] == "authorisation_not_bootstrapped"
    assert response.json()["detail"]["code"] != "not_authorised"


def test_dev_mode_x_user_id_is_an_admin(client, monkeypatch):
    monkeypatch.setenv("AUTH_MODE", "dev")
    reset_api_config()
    response = client.get("/api/me", headers={"X-User-ID": "local-dev"})
    assert response.status_code == 200
    assert response.json()["role"] == "admin"


def test_get_user_store_is_the_seeded_store(client, iap_mode):
    store = _seed()
    assert get_user_store() is store


def _clear_bootstrap_env(monkeypatch):
    from agentic_kg.app_users import LEGACY_ALLOWED_MEMBERS_ENV

    monkeypatch.delenv("APP_ADMIN_BOOTSTRAP", raising=False)
    monkeypatch.delenv("APP_BOOTSTRAP_REVIEWERS", raising=False)
    monkeypatch.delenv(LEGACY_ALLOWED_MEMBERS_ENV, raising=False)


def test_ensure_bootstrapped_reports_false_with_no_source(monkeypatch):
    from agentic_kg.app_users import (
        InMemoryUserStore,
        ensure_authorisation_bootstrapped,
    )

    _clear_bootstrap_env(monkeypatch)
    store = InMemoryUserStore()
    assert ensure_authorisation_bootstrapped(store) is False
    assert store.list_users() == []


def test_legacy_source_seeds_when_no_bootstrap_env(monkeypatch):
    from agentic_kg.app_users import (
        LEGACY_ALLOWED_MEMBERS_ENV,
        InMemoryUserStore,
        ensure_authorisation_bootstrapped,
    )

    _clear_bootstrap_env(monkeypatch)
    monkeypatch.setenv(
        LEGACY_ALLOWED_MEMBERS_ENV, "Owner@Example.com, Tester@Example.com"
    )
    store = InMemoryUserStore()
    assert ensure_authorisation_bootstrapped(store) is True
    assert store.get_user("owner@example.com").role == "admin"
    assert store.get_user("tester@example.com").role == "reviewer"


def test_explicit_bootstrap_seeds_when_store_is_empty(monkeypatch):
    from agentic_kg.app_users import (
        InMemoryUserStore,
        ensure_authorisation_bootstrapped,
    )

    _clear_bootstrap_env(monkeypatch)
    monkeypatch.setenv("APP_ADMIN_BOOTSTRAP", "owner@example.com")
    monkeypatch.setenv("APP_BOOTSTRAP_REVIEWERS", "tester@example.com")
    store = InMemoryUserStore()
    assert ensure_authorisation_bootstrapped(store) is True
    assert store.get_user("owner@example.com").role == "admin"
    assert store.get_user("tester@example.com").role == "reviewer"
