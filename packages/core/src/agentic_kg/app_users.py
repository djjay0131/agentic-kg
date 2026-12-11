"""In-app users, roles and access requests (ADR-0016).

IAP authenticates a person (ADR-0012); this module is the *authorisation*
record. It stores three application-namespace node types in the existing Neo4j
database. They are application state, **never** canonical graph content and
never a KGCS candidate:

* ``App__User`` -- one row per email with a role and an active/disabled status.
* ``App__AccessRequest`` -- a signed-in-but-unauthorised user asking for access.
* ``App__UserAudit`` -- an append-only record of every change.

The store is deliberately small and dependency-free so the API can import it on
a cold start. Two backends ship:

* :class:`InMemoryUserStore` -- deterministic tests and local development.
* :class:`Neo4jUserStore` -- the deployed store, using the same
  ``Neo4jRepository`` session pattern as ``:Canon__AgentRun``.

Uniqueness of ``App__User.email`` and ``App__AccessRequest.id`` is enforced by
the schema manager (``knowledge_graph/schema.py``). "At most one pending request
per email" and the last-admin / self-demotion guards are enforced inside a write
transaction, so two API instances cannot race past them.
"""

from __future__ import annotations

import json
import os
import threading
import uuid
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Any, Literal, Optional, Protocol, runtime_checkable

from pydantic import BaseModel, Field, field_validator

if TYPE_CHECKING:  # pragma: no cover - typing only
    from agentic_kg.knowledge_graph.repository import Neo4jRepository

Role = Literal["viewer", "reviewer", "admin"]
UserStatus = Literal["active", "disabled"]
AccessRequestStatus = Literal["pending", "approved", "denied"]

ROLE_RANK: dict[str, int] = {"viewer": 1, "reviewer": 2, "admin": 3}
ROLES: tuple[str, ...] = ("viewer", "reviewer", "admin")
MAX_NOTE_CHARS = 500

LABEL_APP_USER = "App__User"
LABEL_ACCESS_REQUEST = "App__AccessRequest"
LABEL_USER_AUDIT = "App__UserAudit"


def normalise_email(email: str | None) -> str:
    """Trim and lower-case an email so uniqueness is case-insensitive."""
    return (email or "").strip().lower()


def role_at_least(role: str | None, minimum: str) -> bool:
    """Whether ``role`` satisfies ``minimum`` in the viewer < reviewer < admin order."""
    return ROLE_RANK.get(role or "", 0) >= ROLE_RANK.get(minimum, 99)


def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")


class UserStoreError(Exception):
    """Base class for user-store failures."""


class UserStoreUnavailable(UserStoreError):
    """The store could not be reached; the API must fail closed with 503."""


class UserConflict(UserStoreError):
    """A guard rail refused the change (maps to HTTP 409)."""


class UserNotFound(UserStoreError):
    """The requested user or access request does not exist (maps to 404)."""


class AppUser(BaseModel):
    """One authorisation row."""

    email: str
    role: Role = "viewer"
    status: UserStatus = "active"
    created_at: str = Field(default_factory=_now_iso)
    created_by: str = "bootstrap"
    updated_at: str = Field(default_factory=_now_iso)
    updated_by: str = "bootstrap"

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        email = normalise_email(value)
        if not email:
            raise ValueError("email is required")
        return email

    def snapshot(self) -> dict[str, Any]:
        return {"email": self.email, "role": self.role, "status": self.status}


class AccessRequest(BaseModel):
    """A pending or decided request for access."""

    id: str
    email: str
    requested_at: str = Field(default_factory=_now_iso)
    note: str = ""
    status: AccessRequestStatus = "pending"
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    role_granted: Optional[Role] = None

    @field_validator("email")
    @classmethod
    def _normalise(cls, value: str) -> str:
        email = normalise_email(value)
        if not email:
            raise ValueError("email is required")
        return email

    @field_validator("note")
    @classmethod
    def _limit_note(cls, value: str) -> str:
        note = value or ""
        if len(note) > MAX_NOTE_CHARS:
            raise ValueError(f"note must be at most {MAX_NOTE_CHARS} characters")
        return note


class UserAuditRecord(BaseModel):
    """An immutable record of one change."""

    id: str
    actor: str
    action: str
    email: str
    before: Optional[dict[str, Any]] = None
    after: Optional[dict[str, Any]] = None
    at: str = Field(default_factory=_now_iso)
    source: str = "api"


def _audit(
    *,
    action: str,
    email: str,
    actor: str,
    before: Optional[dict[str, Any]],
    after: Optional[dict[str, Any]],
    source: str = "api",
) -> UserAuditRecord:
    return UserAuditRecord(
        id=f"audit_{uuid.uuid4().hex}",
        actor=normalise_email(actor) if "@" in actor else actor,
        action=action,
        email=normalise_email(email),
        before=before,
        after=after,
        source=source,
    )


@runtime_checkable
class UserStore(Protocol):
    """The authorisation store the API depends on."""

    def get_user(self, email: str) -> Optional[AppUser]: ...

    def list_users(self) -> list[AppUser]: ...

    def count_active_admins(self) -> int: ...

    def ensure_bootstrap_user(
        self, email: str, role: Role, *, actor: str = "bootstrap"
    ) -> AppUser: ...

    def add_user(self, email: str, role: Role, *, actor: str) -> AppUser: ...

    def update_user(
        self,
        email: str,
        *,
        actor: str,
        role: Optional[Role] = None,
        status: Optional[UserStatus] = None,
    ) -> AppUser: ...

    def get_pending_request(self, email: str) -> Optional[AccessRequest]: ...

    def latest_access_request(self, email: str) -> Optional[AccessRequest]: ...

    def create_access_request(
        self, email: str, note: str = ""
    ) -> tuple[AccessRequest, bool]: ...

    def list_access_requests(
        self, *, status: Optional[AccessRequestStatus] = None
    ) -> list[AccessRequest]: ...

    def decide_access_request(
        self,
        request_id: str,
        *,
        approve: bool,
        role: Role = "viewer",
        actor: str,
    ) -> AccessRequest: ...

    def list_audit(self, *, email: Optional[str] = None) -> list[UserAuditRecord]: ...


# ---------------------------------------------------------------------------
# Guards (shared by both backends)
# ---------------------------------------------------------------------------


def _check_update_guards(
    current: AppUser,
    *,
    actor: str,
    role: Optional[Role],
    status: Optional[UserStatus],
    active_admins: int,
) -> None:
    """Refuse a self-demotion/disable or removing the last active admin."""
    actor_email = normalise_email(actor)
    new_role = role or current.role
    new_status = status or current.status

    if actor_email and actor_email == current.email:
        if ROLE_RANK.get(new_role, 0) < ROLE_RANK.get(current.role, 0):
            raise UserConflict("an admin cannot demote themselves")
        if new_status == "disabled" and current.status == "active":
            raise UserConflict("an admin cannot disable themselves")

    removing_admin = current.role == "admin" and current.status == "active" and (
        new_role != "admin" or new_status != "active"
    )
    if removing_admin and active_admins <= 1:
        raise UserConflict("cannot remove or demote the last active admin")


# ---------------------------------------------------------------------------
# In-memory store
# ---------------------------------------------------------------------------


class InMemoryUserStore:
    """Process-local store for tests and local development."""

    def __init__(self) -> None:
        self._users: dict[str, AppUser] = {}
        self._requests: dict[str, AccessRequest] = {}
        self._audit: list[UserAuditRecord] = []
        self._lock = threading.RLock()

    def _record(self, record: UserAuditRecord) -> None:
        self._audit.append(record)

    def get_user(self, email: str) -> Optional[AppUser]:
        with self._lock:
            user = self._users.get(normalise_email(email))
            return user.model_copy(deep=True) if user else None

    def list_users(self) -> list[AppUser]:
        with self._lock:
            return [
                self._users[key].model_copy(deep=True)
                for key in sorted(self._users)
            ]

    def count_active_admins(self) -> int:
        with self._lock:
            return sum(
                1
                for user in self._users.values()
                if user.role == "admin" and user.status == "active"
            )

    def ensure_bootstrap_user(
        self, email: str, role: Role, *, actor: str = "bootstrap"
    ) -> AppUser:
        with self._lock:
            key = normalise_email(email)
            current = self._users.get(key)
            now = _now_iso()
            if current is None:
                user = AppUser(
                    email=key,
                    role=role,
                    status="active",
                    created_at=now,
                    created_by=actor,
                    updated_at=now,
                    updated_by=actor,
                )
                self._users[key] = user
                self._record(
                    _audit(
                        action="bootstrap",
                        email=key,
                        actor=actor,
                        before=None,
                        after=user.snapshot(),
                        source="bootstrap",
                    )
                )
                return user.model_copy(deep=True)
            # Never demote an existing admin, and never resurrect a deliberately
            # disabled user. Promote only when the requested role is higher.
            if ROLE_RANK.get(role, 0) > ROLE_RANK.get(current.role, 0):
                before = current.snapshot()
                current.role = role
                current.updated_at = now
                current.updated_by = actor
                self._record(
                    _audit(
                        action="bootstrap_promote",
                        email=key,
                        actor=actor,
                        before=before,
                        after=current.snapshot(),
                        source="bootstrap",
                    )
                )
            return current.model_copy(deep=True)

    def add_user(self, email: str, role: Role, *, actor: str) -> AppUser:
        with self._lock:
            key = normalise_email(email)
            if key in self._users:
                raise UserConflict(f"user already exists: {key}")
            now = _now_iso()
            user = AppUser(
                email=key,
                role=role,
                status="active",
                created_at=now,
                created_by=actor,
                updated_at=now,
                updated_by=actor,
            )
            self._users[key] = user
            self._record(
                _audit(
                    action="create",
                    email=key,
                    actor=actor,
                    before=None,
                    after=user.snapshot(),
                )
            )
            return user.model_copy(deep=True)

    def update_user(
        self,
        email: str,
        *,
        actor: str,
        role: Optional[Role] = None,
        status: Optional[UserStatus] = None,
    ) -> AppUser:
        with self._lock:
            key = normalise_email(email)
            current = self._users.get(key)
            if current is None:
                raise UserNotFound(f"user not found: {key}")
            _check_update_guards(
                current,
                actor=actor,
                role=role,
                status=status,
                active_admins=self.count_active_admins(),
            )
            before = current.snapshot()
            if role is not None:
                current.role = role
            if status is not None:
                current.status = status
            current.updated_at = _now_iso()
            current.updated_by = actor
            self._record(
                _audit(
                    action="update",
                    email=key,
                    actor=actor,
                    before=before,
                    after=current.snapshot(),
                )
            )
            return current.model_copy(deep=True)

    def get_pending_request(self, email: str) -> Optional[AccessRequest]:
        key = normalise_email(email)
        with self._lock:
            for request in self._requests.values():
                if request.email == key and request.status == "pending":
                    return request.model_copy(deep=True)
        return None

    def latest_access_request(self, email: str) -> Optional[AccessRequest]:
        key = normalise_email(email)
        with self._lock:
            rows = [r for r in self._requests.values() if r.email == key]
        if not rows:
            return None
        rows.sort(key=lambda item: item.requested_at, reverse=True)
        return rows[0].model_copy(deep=True)

    def create_access_request(
        self, email: str, note: str = ""
    ) -> tuple[AccessRequest, bool]:
        key = normalise_email(email)
        with self._lock:
            existing = self.get_pending_request(key)
            if existing is not None:
                return existing, False
            request = AccessRequest(
                id=f"req_{uuid.uuid4().hex}", email=key, note=note
            )
            self._requests[request.id] = request
            self._record(
                _audit(
                    action="access_requested",
                    email=key,
                    actor=key,
                    before=None,
                    after=request.model_dump(mode="json"),
                )
            )
            return request.model_copy(deep=True), True

    def list_access_requests(
        self, *, status: Optional[AccessRequestStatus] = None
    ) -> list[AccessRequest]:
        with self._lock:
            rows = [
                request.model_copy(deep=True)
                for request in self._requests.values()
                if status is None or request.status == status
            ]
        return sorted(rows, key=lambda item: item.requested_at, reverse=True)

    def decide_access_request(
        self,
        request_id: str,
        *,
        approve: bool,
        role: Role = "viewer",
        actor: str,
    ) -> AccessRequest:
        with self._lock:
            request = self._requests.get(request_id)
            if request is None:
                raise UserNotFound(f"access request not found: {request_id}")
            if request.status != "pending":
                raise UserConflict("access request already decided")
            now = _now_iso()
            request.status = "approved" if approve else "denied"
            request.decided_by = actor
            request.decided_at = now
            request.role_granted = role if approve else None
            self._record(
                _audit(
                    action="access_request_approved" if approve else "access_request_denied",
                    email=request.email,
                    actor=actor,
                    before={"status": "pending"},
                    after=request.model_dump(mode="json"),
                )
            )
            if approve:
                user = self._users.get(request.email)
                if user is None:
                    self._users[request.email] = AppUser(
                        email=request.email,
                        role=role,
                        status="active",
                        created_at=now,
                        created_by=actor,
                        updated_at=now,
                        updated_by=actor,
                    )
                else:
                    user.role = role
                    user.status = "active"
                    user.updated_at = now
                    user.updated_by = actor
            return request.model_copy(deep=True)

    def list_audit(self, *, email: Optional[str] = None) -> list[UserAuditRecord]:
        key = normalise_email(email) if email else None
        with self._lock:
            return [
                record.model_copy(deep=True)
                for record in self._audit
                if key is None or record.email == key
            ]


# ---------------------------------------------------------------------------
# Neo4j store
# ---------------------------------------------------------------------------


def _user_from_props(props: dict[str, Any]) -> AppUser:
    return AppUser(
        email=props["email"],
        role=props.get("role", "viewer"),
        status=props.get("status", "active"),
        created_at=props.get("created_at", ""),
        created_by=props.get("created_by", "bootstrap"),
        updated_at=props.get("updated_at", ""),
        updated_by=props.get("updated_by", "bootstrap"),
    )


def _request_from_props(props: dict[str, Any]) -> AccessRequest:
    return AccessRequest(
        id=props["id"],
        email=props["email"],
        requested_at=props.get("requested_at", ""),
        note=props.get("note", "") or "",
        status=props.get("status", "pending"),
        decided_by=props.get("decided_by"),
        decided_at=props.get("decided_at"),
        role_granted=props.get("role_granted"),
    )


def _without_none(props: dict[str, Any]) -> dict[str, Any]:
    """Drop ``None`` values: Neo4j does not store null properties."""
    return {key: value for key, value in props.items() if value is not None}


def _audit_props(record: UserAuditRecord) -> dict[str, Any]:
    return _without_none(
        {
            "id": record.id,
            "actor": record.actor,
            "action": record.action,
            "email": record.email,
            "before": (
                json.dumps(record.before, sort_keys=True)
                if record.before is not None
                else None
            ),
            "after": (
                json.dumps(record.after, sort_keys=True)
                if record.after is not None
                else None
            ),
            "at": record.at,
            "source": record.source,
        }
    )


class Neo4jUserStore:
    """The deployed store, backed by the API's Neo4j repository."""

    def __init__(self, repository: "Neo4jRepository") -> None:
        self._repo = repository

    # -- helpers -----------------------------------------------------------

    def _read(self, fn):
        try:
            with self._repo.session() as session:
                return session.execute_read(fn)
        except UserStoreError:
            raise
        except Exception as exc:  # noqa: BLE001 - fail closed, never 500-shaped allow
            raise UserStoreUnavailable(str(exc)) from exc

    def _write(self, fn):
        try:
            with self._repo.session() as session:
                return session.execute_write(fn)
        except UserStoreError:
            raise
        except Exception as exc:  # noqa: BLE001
            raise UserStoreUnavailable(str(exc)) from exc

    @staticmethod
    def _append_audit(tx: Any, record: UserAuditRecord) -> None:
        tx.run(
            f"CREATE (a:{LABEL_USER_AUDIT} $props)",
            props=_audit_props(record),
        )

    # -- reads -------------------------------------------------------------

    def get_user(self, email: str) -> Optional[AppUser]:
        key = normalise_email(email)

        def _get(tx: Any) -> Optional[dict]:
            record = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) "
                "RETURN u LIMIT 1",
                email=key,
            ).single()
            return dict(record["u"]) if record else None

        props = self._read(_get)
        return _user_from_props(props) if props else None

    def list_users(self) -> list[AppUser]:
        def _list(tx: Any) -> list[dict]:
            result = tx.run(
                f"MATCH (u:{LABEL_APP_USER}) RETURN u ORDER BY u.email"
            )
            return [dict(record["u"]) for record in result]

        return [_user_from_props(props) for props in self._read(_list)]

    def count_active_admins(self) -> int:
        def _count(tx: Any) -> int:
            record = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{role: 'admin', status: 'active'}}) "
                "RETURN count(u) AS count"
            ).single()
            return int(record["count"]) if record else 0

        return self._read(_count)

    # -- writes ------------------------------------------------------------

    def ensure_bootstrap_user(
        self, email: str, role: Role, *, actor: str = "bootstrap"
    ) -> AppUser:
        key = normalise_email(email)

        def _ensure(tx: Any) -> dict:
            now = _now_iso()
            record = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) RETURN u LIMIT 1",
                email=key,
            ).single()
            if record is None:
                props = {
                    "email": key,
                    "role": role,
                    "status": "active",
                    "created_at": now,
                    "created_by": actor,
                    "updated_at": now,
                    "updated_by": actor,
                }
                tx.run(
                    f"CREATE (u:{LABEL_APP_USER} $props)",
                    props=props,
                )
                user = _user_from_props(props)
                self._append_audit(
                    tx,
                    _audit(
                        action="bootstrap",
                        email=key,
                        actor=actor,
                        before=None,
                        after=user.snapshot(),
                        source="bootstrap",
                    ),
                )
                return props
            current = _user_from_props(dict(record["u"]))
            if ROLE_RANK.get(role, 0) > ROLE_RANK.get(current.role, 0):
                tx.run(
                    f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) "
                    "SET u.role = $role, u.updated_at = $now, u.updated_by = $actor",
                    email=key,
                    role=role,
                    now=now,
                    actor=actor,
                )
                updated = current.model_copy(deep=True)
                updated.role = role
                updated.updated_at = now
                updated.updated_by = actor
                self._append_audit(
                    tx,
                    _audit(
                        action="bootstrap_promote",
                        email=key,
                        actor=actor,
                        before=current.snapshot(),
                        after=updated.snapshot(),
                        source="bootstrap",
                    ),
                )
                return updated.model_dump()
            return dict(record["u"])

        return _user_from_props(self._write(_ensure))

    def add_user(self, email: str, role: Role, *, actor: str) -> AppUser:
        key = normalise_email(email)

        def _add(tx: Any) -> dict:
            exists = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) RETURN u LIMIT 1",
                email=key,
            ).single()
            if exists is not None:
                raise UserConflict(f"user already exists: {key}")
            now = _now_iso()
            props = {
                "email": key,
                "role": role,
                "status": "active",
                "created_at": now,
                "created_by": actor,
                "updated_at": now,
                "updated_by": actor,
            }
            tx.run(f"CREATE (u:{LABEL_APP_USER} $props)", props=props)
            user = _user_from_props(props)
            self._append_audit(
                tx,
                _audit(
                    action="create",
                    email=key,
                    actor=actor,
                    before=None,
                    after=user.snapshot(),
                ),
            )
            return props

        return _user_from_props(self._write(_add))

    def update_user(
        self,
        email: str,
        *,
        actor: str,
        role: Optional[Role] = None,
        status: Optional[UserStatus] = None,
    ) -> AppUser:
        key = normalise_email(email)

        def _update(tx: Any) -> dict:
            record = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) RETURN u LIMIT 1",
                email=key,
            ).single()
            if record is None:
                raise UserNotFound(f"user not found: {key}")
            current = _user_from_props(dict(record["u"]))
            count = tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{role: 'admin', status: 'active'}}) "
                "RETURN count(u) AS count"
            ).single()
            active_admins = int(count["count"]) if count else 0
            _check_update_guards(
                current,
                actor=actor,
                role=role,
                status=status,
                active_admins=active_admins,
            )
            before = current.snapshot()
            updated = current.model_copy(deep=True)
            if role is not None:
                updated.role = role
            if status is not None:
                updated.status = status
            updated.updated_at = _now_iso()
            updated.updated_by = actor
            tx.run(
                f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) "
                "SET u.role = $role, u.status = $status, "
                "u.updated_at = $now, u.updated_by = $actor",
                email=key,
                role=updated.role,
                status=updated.status,
                now=updated.updated_at,
                actor=updated.updated_by,
            )
            self._append_audit(
                tx,
                _audit(
                    action="update",
                    email=key,
                    actor=actor,
                    before=before,
                    after=updated.snapshot(),
                ),
            )
            return updated.model_dump()

        return _user_from_props(self._write(_update))

    def get_pending_request(self, email: str) -> Optional[AccessRequest]:
        key = normalise_email(email)

        def _get(tx: Any) -> Optional[dict]:
            record = tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST} "
                "{email: $email, status: 'pending'}) RETURN r LIMIT 1",
                email=key,
            ).single()
            return dict(record["r"]) if record else None

        props = self._read(_get)
        return _request_from_props(props) if props else None

    def latest_access_request(self, email: str) -> Optional[AccessRequest]:
        key = normalise_email(email)

        def _get(tx: Any) -> Optional[dict]:
            record = tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST} {{email: $email}}) "
                "RETURN r ORDER BY r.requested_at DESC LIMIT 1",
                email=key,
            ).single()
            return dict(record["r"]) if record else None

        props = self._read(_get)
        return _request_from_props(props) if props else None

    def create_access_request(
        self, email: str, note: str = ""
    ) -> tuple[AccessRequest, bool]:
        key = normalise_email(email)
        if len(note or "") > MAX_NOTE_CHARS:
            raise UserConflict(f"note must be at most {MAX_NOTE_CHARS} characters")

        def _create(tx: Any) -> tuple[dict, bool]:
            existing = tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST} "
                "{email: $email, status: 'pending'}) RETURN r LIMIT 1",
                email=key,
            ).single()
            if existing is not None:
                return dict(existing["r"]), False
            request = AccessRequest(
                id=f"req_{uuid.uuid4().hex}", email=key, note=note or ""
            )
            props = _without_none(request.model_dump(mode="json"))
            tx.run(f"CREATE (r:{LABEL_ACCESS_REQUEST} $props)", props=props)
            self._append_audit(
                tx,
                _audit(
                    action="access_requested",
                    email=key,
                    actor=key,
                    before=None,
                    after=props,
                ),
            )
            return props, True

        props, created = self._write(_create)
        return _request_from_props(props), created

    def list_access_requests(
        self, *, status: Optional[AccessRequestStatus] = None
    ) -> list[AccessRequest]:
        def _list(tx: Any) -> list[dict]:
            result = tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST}) "
                "WHERE ($status IS NULL OR r.status = $status) "
                "RETURN r ORDER BY r.requested_at DESC",
                status=status,
            )
            return [dict(record["r"]) for record in result]

        return [_request_from_props(props) for props in self._read(_list)]

    def decide_access_request(
        self,
        request_id: str,
        *,
        approve: bool,
        role: Role = "viewer",
        actor: str,
    ) -> AccessRequest:
        def _decide(tx: Any) -> dict:
            record = tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST} {{id: $id}}) RETURN r LIMIT 1",
                id=request_id,
            ).single()
            if record is None:
                raise UserNotFound(f"access request not found: {request_id}")
            request = _request_from_props(dict(record["r"]))
            if request.status != "pending":
                raise UserConflict("access request already decided")
            now = _now_iso()
            new_status = "approved" if approve else "denied"
            tx.run(
                f"MATCH (r:{LABEL_ACCESS_REQUEST} {{id: $id}}) "
                "SET r.status = $status, r.decided_by = $actor, "
                "r.decided_at = $now, r.role_granted = $role",
                id=request_id,
                status=new_status,
                actor=actor,
                now=now,
                role=(role if approve else None),
            )
            request.status = new_status  # type: ignore[assignment]
            request.decided_by = actor
            request.decided_at = now
            request.role_granted = role if approve else None
            self._append_audit(
                tx,
                _audit(
                    action=(
                        "access_request_approved"
                        if approve
                        else "access_request_denied"
                    ),
                    email=request.email,
                    actor=actor,
                    before={"status": "pending"},
                    after=request.model_dump(mode="json"),
                ),
            )
            if approve:
                existing = tx.run(
                    f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) "
                    "RETURN u LIMIT 1",
                    email=request.email,
                ).single()
                if existing is None:
                    tx.run(
                        f"CREATE (u:{LABEL_APP_USER} $props)",
                        props={
                            "email": request.email,
                            "role": role,
                            "status": "active",
                            "created_at": now,
                            "created_by": actor,
                            "updated_at": now,
                            "updated_by": actor,
                        },
                    )
                else:
                    tx.run(
                        f"MATCH (u:{LABEL_APP_USER} {{email: $email}}) "
                        "SET u.role = $role, u.status = 'active', "
                        "u.updated_at = $now, u.updated_by = $actor",
                        email=request.email,
                        role=role,
                        now=now,
                        actor=actor,
                    )
            return request.model_dump(mode="json")

        return _request_from_props(self._write(_decide))

    def list_audit(self, *, email: Optional[str] = None) -> list[UserAuditRecord]:
        key = normalise_email(email) if email else None

        def _list(tx: Any) -> list[dict]:
            result = tx.run(
                f"MATCH (a:{LABEL_USER_AUDIT}) "
                "WHERE ($email IS NULL OR a.email = $email) "
                "RETURN a ORDER BY a.at ASC",
                email=key,
            )
            return [dict(record["a"]) for record in result]

        rows = self._read(_list)
        records: list[UserAuditRecord] = []
        for props in rows:
            before = props.get("before")
            after = props.get("after")
            records.append(
                UserAuditRecord(
                    id=props["id"],
                    actor=props.get("actor", ""),
                    action=props.get("action", ""),
                    email=props.get("email", ""),
                    before=json.loads(before) if before else None,
                    after=json.loads(after) if after else None,
                    at=props.get("at", ""),
                    source=props.get("source", "api"),
                )
            )
        return records


def default_user_store(
    repository: Optional["Neo4jRepository"] = None,
) -> UserStore:
    """Build the default store (Neo4j when a repository is supplied)."""
    if repository is None:
        return InMemoryUserStore()
    return Neo4jUserStore(repository)


#: A runtime-only legacy allowlist. It is not set by Terraform today; it exists
#: so a deployment that already carries an authorisation source can seed from it
#: instead of locking everyone out (see :func:`ensure_authorisation_bootstrapped`).
LEGACY_ALLOWED_MEMBERS_ENV = "APP_ALLOWED_MEMBERS"


def bootstrap_from_env(store: UserStore) -> list[str]:
    """Seed bootstrap users from the environment; returns changed emails.

    ``APP_ADMIN_BOOTSTRAP`` and ``APP_BOOTSTRAP_REVIEWERS`` are comma-separated
    emails. Bootstrap is deny-by-default at the schema level: an empty variable
    does nothing. It is idempotent and never demotes an existing admin.
    """
    changed: list[str] = []
    admins = [
        normalise_email(item)
        for item in os.getenv("APP_ADMIN_BOOTSTRAP", "").split(",")
        if normalise_email(item)
    ]
    reviewers = [
        normalise_email(item)
        for item in os.getenv("APP_BOOTSTRAP_REVIEWERS", "").split(",")
        if normalise_email(item)
    ]
    for email in admins:
        before = store.get_user(email)
        store.ensure_bootstrap_user(email, "admin")
        if before is None or before.role != "admin":
            changed.append(email)
    for email in reviewers:
        before = store.get_user(email)
        store.ensure_bootstrap_user(email, "reviewer")
        if before is None or before.role == "viewer":
            changed.append(email)
    return changed


def _legacy_allowed_members() -> list[str]:
    """Emails from the runtime legacy allowlist, normalised and de-duplicated."""
    seen: dict[str, None] = {}
    for item in os.getenv(LEGACY_ALLOWED_MEMBERS_ENV, "").split(","):
        email = normalise_email(item)
        if email:
            seen.setdefault(email, None)
    return list(seen)


def ensure_authorisation_bootstrapped(store: UserStore) -> bool:
    """Make the authorisation store usable at startup; return whether it is.

    Order of sources when the store is empty: the explicit
    ``APP_ADMIN_BOOTSTRAP`` / ``APP_BOOTSTRAP_REVIEWERS`` env, then the legacy
    ``APP_ALLOWED_MEMBERS`` runtime source (first entry admin, the rest
    reviewers). Returns ``True`` when the store already has users or a source
    seeded some; ``False`` only when the store is empty and no source is
    configured, which the caller reports as ``authorisation_not_bootstrapped``
    (a deploy problem) rather than a silent lockout.
    """
    if store.list_users():
        return True
    bootstrap_from_env(store)
    if store.list_users():
        return True
    for index, email in enumerate(_legacy_allowed_members()):
        store.ensure_bootstrap_user(
            email,
            "admin" if index == 0 else "reviewer",
            actor="bootstrap_legacy",
        )
    return bool(store.list_users())


__all__ = [
    "AccessRequest",
    "AppUser",
    "InMemoryUserStore",
    "LABEL_ACCESS_REQUEST",
    "LABEL_APP_USER",
    "LABEL_USER_AUDIT",
    "MAX_NOTE_CHARS",
    "Neo4jUserStore",
    "ROLES",
    "ROLE_RANK",
    "Role",
    "UserAuditRecord",
    "UserConflict",
    "UserNotFound",
    "UserStatus",
    "UserStore",
    "UserStoreError",
    "UserStoreUnavailable",
    "bootstrap_from_env",
    "default_user_store",
    "ensure_authorisation_bootstrapped",
    "LEGACY_ALLOWED_MEMBERS_ENV",
    "normalise_email",
    "role_at_least",
]
