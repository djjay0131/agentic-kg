"""Neo4j-backed authorisation store and schema constraint (ADR-0016).

Runs against the throwaway testcontainers Neo4j in CI. Docker is not available
on the developer machine this branch was built on, so it is marked
``integration`` and reported as not-run locally.
"""

from __future__ import annotations

import pytest
from agentic_kg.app_users import (
    LABEL_APP_USER,
    Neo4jUserStore,
    UserConflict,
)

pytestmark = pytest.mark.integration


def test_store_round_trip_and_guards(neo4j_repository):
    store = Neo4jUserStore(neo4j_repository)

    admin = store.ensure_bootstrap_user("Root@VT.edu", "admin")
    assert admin.email == "root@vt.edu"
    assert admin.role == "admin"

    # Idempotent and never demotes.
    again = store.ensure_bootstrap_user("root@vt.edu", "reviewer")
    assert again.role == "admin"

    store.add_user("viewer@vt.edu", "viewer", actor="root@vt.edu")
    assert store.get_user("VIEWER@vt.edu").role == "viewer"
    assert store.count_active_admins() == 1

    with pytest.raises(UserConflict):
        store.update_user("root@vt.edu", actor="root@vt.edu", role="reviewer")

    updated = store.update_user(
        "viewer@vt.edu", actor="root@vt.edu", role="reviewer"
    )
    assert updated.role == "reviewer"


def test_one_pending_request_and_approval(neo4j_repository):
    store = Neo4jUserStore(neo4j_repository)
    store.ensure_bootstrap_user("root@vt.edu", "admin")

    first, created = store.create_access_request("New@VT.edu", "please")
    second, created_again = store.create_access_request("new@vt.edu", "again")
    assert created is True
    assert created_again is False
    assert first.id == second.id
    assert len(store.list_access_requests(status="pending")) == 1

    decided = store.decide_access_request(
        first.id, approve=True, role="reviewer", actor="root@vt.edu"
    )
    assert decided.status == "approved"
    user = store.get_user("new@vt.edu")
    assert user is not None and user.role == "reviewer" and user.status == "active"

    assert any(
        record.action == "access_request_approved"
        for record in store.list_audit(email="new@vt.edu")
    )


def test_schema_enforces_unique_email(neo4j_repository):
    with neo4j_repository.session() as session:
        session.run(
            f"CREATE (u:{LABEL_APP_USER} "
            "{email: 'dupe@vt.edu', role: 'viewer', status: 'active'})"
        )
    with pytest.raises(Exception):
        with neo4j_repository.session() as session:
            session.run(
                f"CREATE (u:{LABEL_APP_USER} "
                "{email: 'dupe@vt.edu', role: 'viewer', status: 'active'})"
            )
