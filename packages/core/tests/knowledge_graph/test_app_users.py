"""In-memory authorisation store: roles, guards, audit (ADR-0016)."""

from __future__ import annotations

import pytest
from agentic_kg.app_users import (
    MAX_NOTE_CHARS,
    InMemoryUserStore,
    UserConflict,
    UserNotFound,
    bootstrap_from_env,
    normalise_email,
)


def test_email_is_normalised_on_write_and_read():
    store = InMemoryUserStore()
    user = store.add_user("  Alice@VT.EDU ", "viewer", actor="admin@vt.edu")
    assert user.email == "alice@vt.edu"
    assert store.get_user("ALICE@vt.edu") is not None
    assert store.get_user("  alice@vt.edu  ") is not None


def test_duplicate_user_is_a_conflict():
    store = InMemoryUserStore()
    store.add_user("alice@vt.edu", "viewer", actor="admin@vt.edu")
    with pytest.raises(UserConflict):
        store.add_user("ALICE@vt.edu", "viewer", actor="admin@vt.edu")


def test_one_pending_request_per_email():
    store = InMemoryUserStore()
    first, created = store.create_access_request("New@VT.edu", "please")
    second, created_again = store.create_access_request("new@vt.edu", "again")

    assert created is True
    assert created_again is False
    assert first.id == second.id
    assert first.email == "new@vt.edu"
    assert first.note == "please"  # the repeat does not overwrite the note
    assert len(store.list_access_requests(status="pending")) == 1


def test_note_over_the_limit_is_refused():
    store = InMemoryUserStore()
    with pytest.raises(Exception):
        store.create_access_request("new@vt.edu", "x" * (MAX_NOTE_CHARS + 1))


def test_last_active_admin_cannot_be_demoted_or_disabled():
    store = InMemoryUserStore()
    store.add_user("admin@vt.edu", "admin", actor="admin@vt.edu")

    with pytest.raises(UserConflict):
        store.update_user(
            "admin@vt.edu", actor="other-admin@vt.edu", role="reviewer"
        )
    with pytest.raises(UserConflict):
        store.update_user(
            "admin@vt.edu", actor="other-admin@vt.edu", status="disabled"
        )


def test_self_demotion_and_self_disable_are_refused():
    store = InMemoryUserStore()
    store.add_user("root@vt.edu", "admin", actor="root@vt.edu")
    store.add_user("second@vt.edu", "admin", actor="root@vt.edu")

    # Two admins exist, so the last-admin rule would allow it, but the
    # self-demotion guard still refuses.
    with pytest.raises(UserConflict):
        store.update_user("root@vt.edu", actor="root@vt.edu", role="reviewer")
    with pytest.raises(UserConflict):
        store.update_user("root@vt.edu", actor="root@vt.edu", status="disabled")


def test_another_admin_can_demote_when_two_exist():
    store = InMemoryUserStore()
    store.add_user("root@vt.edu", "admin", actor="root@vt.edu")
    store.add_user("second@vt.edu", "admin", actor="root@vt.edu")

    updated = store.update_user(
        "second@vt.edu", actor="root@vt.edu", role="reviewer"
    )
    assert updated.role == "reviewer"
    assert store.count_active_admins() == 1


def test_disabled_admin_is_not_an_active_admin():
    store = InMemoryUserStore()
    store.add_user("root@vt.edu", "admin", actor="root@vt.edu")
    store.add_user("second@vt.edu", "admin", actor="root@vt.edu")
    store.update_user("second@vt.edu", actor="root@vt.edu", status="disabled")

    assert store.count_active_admins() == 1
    with pytest.raises(UserConflict):
        store.update_user("root@vt.edu", actor="second@vt.edu", role="viewer")


def test_update_missing_user_is_not_found():
    store = InMemoryUserStore()
    with pytest.raises(UserNotFound):
        store.update_user("nobody@vt.edu", actor="root@vt.edu", role="viewer")


def test_bootstrap_is_idempotent_and_audited(monkeypatch):
    store = InMemoryUserStore()
    monkeypatch.setenv("APP_ADMIN_BOOTSTRAP", "Root@VT.edu")
    monkeypatch.setenv("APP_BOOTSTRAP_REVIEWERS", "rev@vt.edu")

    changed = bootstrap_from_env(store)
    assert set(changed) == {"root@vt.edu", "rev@vt.edu"}
    assert store.get_user("root@vt.edu").role == "admin"
    assert store.get_user("rev@vt.edu").role == "reviewer"

    # A second run changes nothing and does not duplicate audit rows.
    before = len(store.list_audit())
    changed_again = bootstrap_from_env(store)
    assert changed_again == []
    assert len(store.list_audit()) == before
    assert {record.action for record in store.list_audit()} == {"bootstrap"}
    assert {record.source for record in store.list_audit()} == {"bootstrap"}


def test_bootstrap_never_demotes_an_existing_admin(monkeypatch):
    store = InMemoryUserStore()
    store.add_user("root@vt.edu", "admin", actor="root@vt.edu")
    monkeypatch.setenv("APP_BOOTSTRAP_REVIEWERS", "root@vt.edu")
    monkeypatch.delenv("APP_ADMIN_BOOTSTRAP", raising=False)

    changed = bootstrap_from_env(store)
    assert changed == []
    assert store.get_user("root@vt.edu").role == "admin"


def test_bootstrap_promotes_a_lower_role(monkeypatch):
    store = InMemoryUserStore()
    store.add_user("root@vt.edu", "viewer", actor="root@vt.edu")
    monkeypatch.setenv("APP_ADMIN_BOOTSTRAP", "root@vt.edu")

    bootstrap_from_env(store)
    assert store.get_user("root@vt.edu").role == "admin"
    actions = [record.action for record in store.list_audit()]
    assert "bootstrap_promote" in actions


def test_approving_a_request_creates_an_active_user():
    store = InMemoryUserStore()
    request, _ = store.create_access_request("new@vt.edu", "hi")

    decided = store.decide_access_request(
        request.id, approve=True, role="reviewer", actor="admin@vt.edu"
    )

    assert decided.status == "approved"
    assert decided.role_granted == "reviewer"
    user = store.get_user("new@vt.edu")
    assert user is not None
    assert user.role == "reviewer"
    assert user.status == "active"


def test_denying_a_request_does_not_create_a_user():
    store = InMemoryUserStore()
    request, _ = store.create_access_request("new@vt.edu", "hi")

    decided = store.decide_access_request(
        request.id, approve=False, actor="admin@vt.edu"
    )

    assert decided.status == "denied"
    assert store.get_user("new@vt.edu") is None


def test_deciding_a_request_twice_is_a_conflict():
    store = InMemoryUserStore()
    request, _ = store.create_access_request("new@vt.edu")
    store.decide_access_request(request.id, approve=True, actor="admin@vt.edu")

    with pytest.raises(UserConflict):
        store.decide_access_request(
            request.id, approve=False, actor="admin@vt.edu"
        )


def test_every_change_appends_audit_rows():
    store = InMemoryUserStore()
    store.add_user("a@vt.edu", "viewer", actor="root@vt.edu")
    store.update_user("a@vt.edu", actor="root@vt.edu", role="reviewer")

    records = store.list_audit(email="a@vt.edu")
    assert [record.action for record in records] == ["create", "update"]
    assert records[1].before == {"email": "a@vt.edu", "role": "viewer", "status": "active"}
    assert records[1].after == {
        "email": "a@vt.edu",
        "role": "reviewer",
        "status": "active",
    }


def test_normalise_email_helper():
    assert normalise_email("  A@B.COM ") == "a@b.com"
    assert normalise_email(None) == ""
