"""Platform administration (docs/openapi.json: /admin/*).

Who is an administrator, and why it is decided this way:

* The flag lives on `users.is_platform_admin`, a column only a database migration and this
  module's own endpoints can write.
* It is set from `AUTH0_ADMIN_SUBS` — a comma-separated list of provider subjects in the
  deployment's server-side environment. It is *never* read from a request body, a query string, a
  JWT claim, `app_metadata`, or any other value a user can influence, so self-promotion is not
  merely blocked by a check that could be forgotten — there is no code path that accepts a
  promotion from the client at all.
* The flag is re-derived from configuration on every authenticated request (see
  `deps._auth0_bearer`) and on every local login (see `AuthService.login`), so removing someone
  from the list revokes their rights without a database edit.

Everything here is read-only apart from account status, which is a deliberately small surface:
an operator needs to be able to suspend an abusive account, and nothing more.
"""

from __future__ import annotations

import uuid
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Query
from pydantic import BaseModel
from sqlalchemy import func, select

from app.api.deps import ApiError, AuthDep, AuthServiceDep, CSRFDep, DbDep
from app.db.models import Project, User, Workspace
from app.db.repositories import AuditRepository, UserRepository

router = APIRouter(prefix="/admin", tags=["Admin"])


def require_platform_admin(auth_ctx: AuthDep) -> User:
    """The gate every admin route depends on.

    A 403 — not a 404 — is correct here: the caller is authenticated, and hiding the existence of
    the admin area from a signed-in non-administrator would only make support harder. Nothing in
    the response body names another account.
    """
    if not auth_ctx.user.is_platform_admin:
        raise ApiError(
            "forbidden",
            "platform administrator rights are required for this endpoint",
            status_code=403,
        )
    return auth_ctx.user


PlatformAdminDep = Annotated[User, Depends(require_platform_admin)]


# --------------------------------------------------------------------------- schemas


class AdminUserOut(BaseModel):
    id: uuid.UUID
    email: str
    display_name: str
    status: str
    is_platform_admin: bool
    # Whether the account was created through the identity provider. Exposed instead of the raw
    # subject: an operator needs to know how an account authenticates, not who it is at Auth0.
    linked_to_provider: bool
    email_verified: bool
    last_login_at: str | None = None
    created_at: str | None = None


class AdminUserList(BaseModel):
    items: list[AdminUserOut]
    total: int
    limit: int
    offset: int


class AdminStats(BaseModel):
    users: int
    active_users: int
    workspaces: int
    projects: int
    provider_linked_users: int


class StatusUpdate(BaseModel):
    status: Literal["active", "suspended"]
    reason: str | None = None


def _to_out(user: User) -> AdminUserOut:
    return AdminUserOut(
        id=user.id,
        email=user.email,
        display_name=user.display_name,
        status=user.status,
        is_platform_admin=user.is_platform_admin,
        linked_to_provider=user.auth0_sub is not None,
        email_verified=user.email_verified_at is not None,
        last_login_at=user.last_login_at.isoformat() if user.last_login_at else None,
        created_at=user.created_at.isoformat() if user.created_at else None,
    )


# --------------------------------------------------------------------------- routes


@router.get("/users", response_model=AdminUserList, summary="List Users")
def list_users(
    _admin: PlatformAdminDep,
    db: DbDep,
    q: Annotated[str | None, Query(max_length=200)] = None,
    limit: Annotated[int, Query(ge=1, le=100)] = 25,
    offset: Annotated[int, Query(ge=0)] = 0,
) -> AdminUserList:
    """Paginated account list, optionally filtered by email or display name."""
    stmt = select(User)
    count_stmt = select(func.count()).select_from(User)
    if q and q.strip():
        pattern = f"%{q.strip()}%"
        clause = User.email.ilike(pattern) | User.display_name.ilike(pattern)
        stmt = stmt.where(clause)
        count_stmt = count_stmt.where(clause)
    total = db.scalar(count_stmt) or 0
    rows = db.scalars(stmt.order_by(User.created_at.desc()).limit(limit).offset(offset)).all()
    return AdminUserList(items=[_to_out(u) for u in rows], total=total, limit=limit, offset=offset)


@router.get("/stats", response_model=AdminStats, summary="Get Platform Stats")
def platform_stats(_admin: PlatformAdminDep, db: DbDep) -> AdminStats:
    return AdminStats(
        users=db.scalar(select(func.count()).select_from(User)) or 0,
        active_users=db.scalar(
            select(func.count()).select_from(User).where(User.status == "active")
        )
        or 0,
        workspaces=db.scalar(select(func.count()).select_from(Workspace)) or 0,
        projects=db.scalar(select(func.count()).select_from(Project)) or 0,
        provider_linked_users=db.scalar(
            select(func.count()).select_from(User).where(User.auth0_sub.is_not(None))
        )
        or 0,
    )


@router.post("/users/{user_id}/status", response_model=AdminUserOut, summary="Set User Status")
def set_user_status(
    user_id: uuid.UUID,
    payload: StatusUpdate,
    admin: PlatformAdminDep,
    db: DbDep,
    auth: AuthServiceDep,
    _csrf: CSRFDep,
) -> AdminUserOut:
    """Suspend or reinstate an account and revoke its live sessions.

    Suspension is enforced at authentication time (`status != active` is a 403 in both the local
    and provider paths), so revoking sessions here is about immediacy, not about correctness: an
    already-issued session would otherwise keep working until it expired.
    """
    target = UserRepository(db).get(user_id)
    if target is None:
        raise ApiError("not_found", "user not found", status_code=404)
    if target.id == admin.id:
        # An administrator disabling themselves is never intended, and it is the fastest way to
        # lock a deployment out of its own admin surface.
        raise ApiError(
            "forbidden", "an administrator cannot change their own status", status_code=403
        )
    if target.is_platform_admin:
        raise ApiError(
            "forbidden",
            "administrator accounts are managed by configuration, not through this endpoint",
            status_code=403,
        )

    target.status = payload.status
    if payload.status == "suspended":
        auth.revoke_all_sessions(user_id=target.id)
    AuditRepository(db).record(
        action="admin.user_status",
        actor_user_id=admin.id,
        target_type="user",
        target_id=target.id,
        detail={"status": payload.status, "reason": (payload.reason or "")[:500]},
    )
    db.commit()
    return _to_out(target)


@router.get("/users/{user_id}", response_model=AdminUserOut, summary="Get User")
def get_user(user_id: uuid.UUID, _admin: PlatformAdminDep, db: DbDep) -> AdminUserOut:
    target = UserRepository(db).get(user_id)
    if target is None:
        raise ApiError("not_found", "user not found", status_code=404)
    return _to_out(target)
