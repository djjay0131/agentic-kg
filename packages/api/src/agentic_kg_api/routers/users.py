"""In-app user management, access requests and ``/api/me`` (ADR-0016).

``/api/me`` and ``POST /api/access-requests`` are reachable by any *verified*
identity, including one with no active ``AppUser`` — that is how a signed-in
Google account asks for access. Everything under ``/api/admin`` requires an
admin; the global authorisation dependency enforces that as well, so the
``require_role`` dependency here is defence in depth.
"""

from __future__ import annotations

import logging
from typing import Literal, Optional

from agentic_kg.app_users import (
    MAX_NOTE_CHARS,
    AccessRequest,
    AppUser,
    UserConflict,
    UserNotFound,
    UserStore,
    UserStoreUnavailable,
)
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from pydantic import BaseModel, Field

from agentic_kg_api.authorisation import (
    Actor,
    get_user_store,
    require_role,
    resolve_actor,
)

logger = logging.getLogger(__name__)

router = APIRouter(tags=["users"])
admin_router = APIRouter(prefix="/api/admin", tags=["admin"])

RoleLiteral = Literal["viewer", "reviewer", "admin"]
StatusLiteral = Literal["active", "disabled"]
RequestStatusLiteral = Literal["pending", "approved", "denied"]


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class MeResponse(BaseModel):
    email: str
    role: Optional[str] = None
    status: Optional[str] = None
    authorised: bool = False
    machine: bool = False


class AccessRequestCreate(BaseModel):
    note: str = Field(default="", max_length=MAX_NOTE_CHARS)


class AccessRequestResponse(BaseModel):
    id: str
    email: str
    requested_at: str
    note: str
    status: str
    decided_by: Optional[str] = None
    decided_at: Optional[str] = None
    role_granted: Optional[str] = None

    @classmethod
    def from_model(cls, request: AccessRequest) -> "AccessRequestResponse":
        return cls(**request.model_dump())


class AccessRequestListResponse(BaseModel):
    requests: list[AccessRequestResponse]
    total: int


class UserResponse(BaseModel):
    email: str
    role: str
    status: str
    created_at: str
    created_by: str
    updated_at: str
    updated_by: str

    @classmethod
    def from_model(cls, user: AppUser) -> "UserResponse":
        return cls(**user.model_dump())


class UserListResponse(BaseModel):
    users: list[UserResponse]
    total: int


class UserCreate(BaseModel):
    email: str
    role: RoleLiteral = "viewer"


class UserUpdate(BaseModel):
    role: Optional[RoleLiteral] = None
    status: Optional[StatusLiteral] = None


class ApproveRequest(BaseModel):
    role: RoleLiteral = "viewer"


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _unavailable(exc: UserStoreUnavailable) -> HTTPException:
    logger.error("user store unavailable: %s", exc)
    return HTTPException(status_code=503, detail="user store unavailable")


# ---------------------------------------------------------------------------
# Self-service
# ---------------------------------------------------------------------------


@router.get("/api/me", response_model=MeResponse)
def me(request: Request) -> MeResponse:
    """The verified identity, its resolved role, and whether it is authorised."""
    actor: Optional[Actor] = resolve_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="no verified identity")
    return MeResponse(
        email=actor.email,
        role=actor.role if actor.authorised else None,
        status=actor.status if actor.authorised else None,
        authorised=actor.authorised,
        machine=actor.machine,
    )


@router.get(
    "/api/access-requests/mine", response_model=Optional[AccessRequestResponse]
)
def my_access_request(
    request: Request,
    store: UserStore = Depends(get_user_store),
) -> Optional[AccessRequestResponse]:
    """The current user's most recent access request (any status), if any."""
    actor = resolve_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="no verified identity")
    try:
        access_request = store.latest_access_request(actor.email)
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    return (
        AccessRequestResponse.from_model(access_request)
        if access_request is not None
        else None
    )


@router.post("/api/access-requests", response_model=AccessRequestResponse)
def request_access(
    payload: AccessRequestCreate,
    request: Request,
    store: UserStore = Depends(get_user_store),
) -> AccessRequestResponse:
    """A signed-in, unauthorised user asks for access.

    Repeating the call returns the existing pending request rather than
    creating a second one. An already-active user is refused.
    """
    actor = resolve_actor(request)
    if actor is None:
        raise HTTPException(status_code=401, detail="no verified identity")
    if actor.authorised:
        raise HTTPException(
            status_code=409,
            detail={"code": "already_authorised", "message": "this account already has access"},
        )
    try:
        access_request, _created = store.create_access_request(
            actor.email, payload.note
        )
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return AccessRequestResponse.from_model(access_request)


# ---------------------------------------------------------------------------
# Admin: users
# ---------------------------------------------------------------------------


@admin_router.get("/users", response_model=UserListResponse)
def list_users(
    _actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> UserListResponse:
    try:
        users = store.list_users()
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    return UserListResponse(
        users=[UserResponse.from_model(user) for user in users],
        total=len(users),
    )


@admin_router.post("/users", response_model=UserResponse, status_code=201)
def add_user(
    payload: UserCreate,
    actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> UserResponse:
    try:
        user = store.add_user(payload.email, payload.role, actor=actor.email)
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return UserResponse.from_model(user)


@admin_router.patch("/users/{email}", response_model=UserResponse)
def update_user(
    email: str,
    payload: UserUpdate,
    actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> UserResponse:
    if payload.role is None and payload.status is None:
        raise HTTPException(
            status_code=400, detail="provide a role or a status to change"
        )
    try:
        user = store.update_user(
            email, actor=actor.email, role=payload.role, status=payload.status
        )
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    except UserNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return UserResponse.from_model(user)


# ---------------------------------------------------------------------------
# Admin: access requests
# ---------------------------------------------------------------------------


@admin_router.get("/access-requests", response_model=AccessRequestListResponse)
def list_access_requests(
    status: Optional[RequestStatusLiteral] = Query(default=None),
    _actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> AccessRequestListResponse:
    try:
        requests = store.list_access_requests(status=status)
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    return AccessRequestListResponse(
        requests=[AccessRequestResponse.from_model(item) for item in requests],
        total=len(requests),
    )


@admin_router.post(
    "/access-requests/{request_id}/approve", response_model=AccessRequestResponse
)
def approve_access_request(
    request_id: str,
    payload: ApproveRequest,
    actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> AccessRequestResponse:
    try:
        decided = store.decide_access_request(
            request_id, approve=True, role=payload.role, actor=actor.email
        )
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    except UserNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return AccessRequestResponse.from_model(decided)


@admin_router.post(
    "/access-requests/{request_id}/deny", response_model=AccessRequestResponse
)
def deny_access_request(
    request_id: str,
    actor: Actor = Depends(require_role("admin")),
    store: UserStore = Depends(get_user_store),
) -> AccessRequestResponse:
    try:
        decided = store.decide_access_request(
            request_id, approve=False, actor=actor.email
        )
    except UserStoreUnavailable as exc:
        raise _unavailable(exc)
    except UserNotFound as exc:
        raise HTTPException(status_code=404, detail=str(exc))
    except UserConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc))
    return AccessRequestResponse.from_model(decided)


__all__ = ["router", "admin_router"]
