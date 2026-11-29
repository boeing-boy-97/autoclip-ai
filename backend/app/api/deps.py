"""FastAPI dependencies: database, current user, workspace authorization, CSRF, rate limits.

Authorization is resolved once, here, and every route declares the minimum role it needs. The
repository layer additionally requires `workspace_id` for every query, so a route that forgets to
authorize still cannot read another workspace's rows.

Two rules are enforced by construction rather than by reviewer attention:

* the minimum role is a `Literal` taken from `ROLE_RANK`, so a non-existent role (`"member"`, say)
  is a type error and can never silently degrade the check to "anything goes";
* CSRF is decided from the *credential that actually authenticated the request*, not from whatever
  headers happen to be present, so adding `Authorization: Bearer …` to a cookie-authenticated
  request cannot skip the token check.
"""

from __future__ import annotations

import threading
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Annotated, Literal

import redis
from fastapi import Depends, Header, Request
from sqlalchemy.orm import Session as DbSession

from app.core.config import Settings, get_settings
from app.core.paths import REPO_ROOT
from app.core.ratelimit import FixedWindowLimiter
from app.core.security import PasswordService, password_service
from app.db.models import Session, User, Workspace
from app.db.repositories import NotFoundError, UserRepository, WorkspaceRepository
from app.db.session import get_db
from app.services.auth import AuthService, LoginThrottle
from app.services.auth0 import Auth0Error, Auth0Validator

Role = Literal["viewer", "editor", "admin", "owner"]
# Keyed by plain `str` so a lookup with a role read from the database type-checks; the `Role`
# literal on `workspace_access` is what keeps call sites honest.
ROLE_RANK: dict[str, int] = {"viewer": 1, "editor": 2, "admin": 3, "owner": 4}

SAFE_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})


class ApiError(Exception):
    """Raised by dependencies/routes; rendered as problem+json by the app's handler."""

    def __init__(
        self,
        code: str,
        detail: str,
        *,
        status_code: int = 400,
        title: str | None = None,
        headers: dict[str, str] | None = None,
    ) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code
        self.title = title or code.replace("_", " ").capitalize()
        self.headers = headers or {}


@dataclass(slots=True)
class AuthContext:
    user: User
    session_token: str
    # None for Auth0 bearer requests: the provider's token *is* the session, so no row exists.
    session_row: Session | None
    # Which credential authenticated this request. Drives the CSRF decision in `require_csrf`.
    via: Literal["cookie", "bearer", "auth0"] = "cookie"


@dataclass(slots=True)
class WorkspaceContext:
    workspace: Workspace
    role: str
    user: User


def settings_dep() -> Settings:
    return get_settings()


SettingsDep = Annotated[Settings, Depends(settings_dep)]
DbDep = Annotated[DbSession, Depends(get_db)]


def get_redis(settings: SettingsDep) -> Iterator[redis.Redis]:
    client = redis.from_url(settings.redis_url, decode_responses=False)
    try:
        yield client
    finally:
        client.close()


RedisDep = Annotated[redis.Redis, Depends(get_redis)]


def get_passwords(settings: SettingsDep) -> PasswordService:
    return password_service(settings)


PasswordsDep = Annotated[PasswordService, Depends(get_passwords)]


def get_auth_service(
    db: DbDep,
    settings: SettingsDep,
    passwords: PasswordsDep,
    rds: RedisDep,
) -> AuthService:
    throttle = LoginThrottle(rds) if settings.rate_limit_per_minute else None
    return AuthService(db, settings, passwords, throttle=throttle)


AuthServiceDep = Annotated[AuthService, Depends(get_auth_service)]


# --------------------------------------------------------------------------- auth0
#
# The validator is process-wide: its JWKS cache is the whole point of holding an instance, and
# rebuilding it per request would refetch the tenant's keys on every call. It is created lazily so
# that a deployment running `AUTH_MODE=local` never touches Auth0 at all, and so that an
# unconfigured tenant produces an error on the auth routes rather than at import time.
class _ValidatorCache:
    """One validator per distinct tenant configuration, replaced when settings change."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._validator: Auth0Validator | None = None
        self._key: str | None = None

    def get(self, settings: Settings) -> Auth0Validator:
        key = f"{settings.auth0_issuer}|{settings.auth0_audience}|{settings.auth0_client_id}"
        with self._lock:
            if self._validator is None or self._key != key:
                self._validator = Auth0Validator(settings)
                self._key = key
            return self._validator

    def reset(self) -> None:
        with self._lock:
            self._validator = None
            self._key = None


_auth0_validators = _ValidatorCache()


def get_auth0_validator(settings: SettingsDep) -> Auth0Validator:
    return _auth0_validators.get(settings)


Auth0ValidatorDep = Annotated[Auth0Validator, Depends(get_auth0_validator)]


def reset_auth0_validator() -> None:
    """Drop the cached validator. Used by tests and after a settings change."""
    _auth0_validators.reset()


_CHALLENGE = {"WWW-Authenticate": "Cookie, Bearer"}


def _unauthenticated(detail: str) -> ApiError:
    return ApiError("unauthenticated", detail, status_code=401, headers=_CHALLENGE)


def _auth0_bearer(
    token: str,
    *,
    db: DbSession,
    settings: SettingsDep,
) -> AuthContext:
    """Resolve an Auth0 access token to the same `AuthContext` a session cookie produces.

    The token is verified *here*, on the server, and only the resulting subject is used to look the
    account up. No user id, email or role is ever taken from the client. There is deliberately no
    session row for this path: an Auth0 token is a self-contained, expiring credential, so the
    provider is the session store. `session_token` therefore carries the raw token (only so that
    audit records and logs can distinguish the path) and `session_row` is None — every consumer
    below is written to handle that.
    """
    try:
        identity = _auth0_validators.get(settings).verify(token)
    except Auth0Error as exc:
        # A tenant outage is a 503, not a 401: telling a user their token is invalid when the key
        # set could not be fetched would make them sign out pointlessly.
        raise ApiError(
            exc.code, exc.detail, status_code=exc.status_code, headers=_CHALLENGE
        ) from exc

    user = UserRepository(db).get_by_subject(identity.subject)
    if user is None:
        # Signature-valid token for an identity that was never synchronised. That normally means
        # the SPA skipped the exchange step; it is an authentication failure, not a server error.
        raise _unauthenticated("token subject is not linked to an account; sign in again")
    if user.status != "active":
        raise ApiError("forbidden", f"this account is {user.status}", status_code=403)
    # Keep the admin flag in step with configuration on every authenticated call, so removing
    # someone from AUTH0_ADMIN_SUBS takes effect without waiting for a profile sync.
    expected_admin = identity.subject in settings.auth0_admin_subjects
    if user.is_platform_admin != expected_admin:
        user.is_platform_admin = expected_admin
        db.flush()
    return AuthContext(user=user, session_token=token, session_row=None, via="auth0")


def current_auth(
    auth: AuthServiceDep,
    request: Request,
    settings: SettingsDep,
    db: DbDep,
    authorization: Annotated[str | None, Header()] = None,
) -> AuthContext:
    """Authenticate via session cookie or bearer credential.

    Precedence, and the reason for it:

    1. **Session cookie** — set by `/auth/login` (local) or `/auth/auth0/exchange` (Auth0). The
       cookie wins when present so that a request carrying both is treated as browser-originated
       and must therefore pass CSRF.
    2. **Bearer, JWT-shaped** — an Auth0 access token, verified against the tenant's JWKS.
    3. **Bearer, opaque** — a session token, for tests and automation.

    Only when Auth0 is configured does step 2 exist at all; otherwise the bearer path stays exactly
    what it was.
    """
    token: str | None = None
    via: Literal["cookie", "bearer", "auth0"] = "cookie"
    session_cookie = request.cookies.get(settings.session_cookie_name)
    if session_cookie:
        token, via = session_cookie, "cookie"
    elif authorization and authorization.lower().startswith("bearer "):
        token = authorization[7:].strip()
        # A JWT has three dot-separated segments; an opaque session token does not. Distinguishing
        # on shape (not on a claim inside the untrusted token) is what selects the validator.
        via = "auth0" if token.count(".") == 2 and settings.auth0_configured else "bearer"
    if not token:
        raise _unauthenticated("authentication required")

    if via == "auth0":
        return _auth0_bearer(token, db=db, settings=settings)

    resolved = auth.resolve_session(token)
    if resolved is None:
        raise _unauthenticated("session is invalid or expired")
    user, row = resolved
    return AuthContext(user=user, session_token=token, session_row=row, via=via)


AuthDep = Annotated[AuthContext, Depends(current_auth)]


def require_csrf(
    request: Request,
    auth_ctx: AuthDep,
    auth: AuthServiceDep,
    settings: SettingsDep,
    x_csrf_token: Annotated[str | None, Header()] = None,
) -> None:
    """Enforce double-submit CSRF on mutating requests.

    The decision follows the credential, not the headers:

    * a request authenticated by a **bearer** token or an **Auth0 access token**, and carrying no
      session cookie, is exempt — there is no ambient credential for another origin to borrow;
    * anything else (cookie-authenticated, or a bearer header sent *alongside* a session cookie)
      must present a token that matches the digest stored with the session.

    The previous implementation exempted any request with a bearer header, which let a cross-site
    request attach `Authorization: Bearer x` to a cookie-authenticated call and skip CSRF entirely.
    """
    if request.method in SAFE_METHODS or not settings.csrf_enabled:
        return
    cookie_present = bool(request.cookies.get(settings.session_cookie_name))
    if auth_ctx.via in ("bearer", "auth0") and not cookie_present:
        # No ambient credential means nothing for another origin to borrow.
        return
    if auth_ctx.session_row is None:
        # A token-authenticated request that *also* carries a session cookie: the cookie is ambient
        # but the token is not the cookie's session, so there is no digest to compare against.
        # Refuse rather than skip — a browser will never legitimately produce this shape.
        raise ApiError(
            "forbidden",
            "this request mixes an access token with a session cookie; resend it as one or the "
            "other",
            status_code=403,
        )
    if not x_csrf_token:
        raise ApiError(
            "forbidden", "CSRF token required for cookie-authenticated requests", status_code=403
        )
    if not auth.verify_csrf(auth_ctx.session_row, x_csrf_token):
        raise ApiError("forbidden", "CSRF token invalid or missing", status_code=403)


CSRFDep = Annotated[None, Depends(require_csrf)]


# --------------------------------------------------------------------------- rate limiting


class _RateLimit:
    """Base for the two identity strategies; subclasses supply the key and the limit."""

    scope = "request"
    limit_setting = "rate_limit_per_minute"
    window_seconds = 60

    def _enforce(self, rds: redis.Redis, settings: Settings, identity: str) -> None:
        limit = int(getattr(settings, self.limit_setting, 0))
        decision = FixedWindowLimiter(rds).consume(
            scope=self.scope,
            identity=identity,
            limit=limit,
            window_seconds=self.window_seconds,
        )
        if not decision.allowed:
            raise ApiError(
                "rate_limited",
                f"too many requests; retry in {decision.retry_after_seconds} seconds",
                status_code=429,
                headers=decision.as_headers(),
            )


class UserRateLimit(_RateLimit):
    """Limit a mutating route per authenticated user (survives IP changes, unlike IP limits)."""

    def __init__(self, scope: str, *, limit_setting: str, window_seconds: int) -> None:
        self.scope = scope
        self.limit_setting = limit_setting
        self.window_seconds = window_seconds

    def __call__(self, auth_ctx: AuthDep, rds: RedisDep, settings: SettingsDep) -> None:
        self._enforce(rds, settings, str(auth_ctx.user.id))


class IpRateLimit(_RateLimit):
    """Limit an unauthenticated route per client IP (login, registration)."""

    def __init__(self, scope: str, *, limit_setting: str, window_seconds: int) -> None:
        self.scope = scope
        self.limit_setting = limit_setting
        self.window_seconds = window_seconds

    def __call__(self, request: Request, rds: RedisDep, settings: SettingsDep) -> None:
        identity = request.client.host if request.client else "unknown"
        self._enforce(rds, settings, identity)


# --------------------------------------------------------------------------- authorization


# --------------------------------------------------------------------------- query validation
#
# Database columns typed as PostgreSQL enums reject an unknown label with a `DataError` during
# execution, which surfaces as a 500 for what is plainly a bad request. Filters are therefore
# validated at the HTTP boundary against the same labels the enum type accepts. Keep these in sync
# with `backend/app/db/models/__init__.py`; `tests/unit/test_api_filters.py` fails if they drift.


def _labels(*values: str) -> frozenset[str]:
    return frozenset(values)


PROJECT_STATUSES = _labels(
    "CREATED",
    "SOURCE_VALIDATION",
    "INGESTING",
    "MEDIA_INSPECTION",
    "AUDIO_EXTRACTION",
    "TRANSCRIPTION",
    "VISUAL_ANALYSIS",
    "SEMANTIC_ANALYSIS",
    "MOMENT_DETECTION",
    "CLIP_RANKING",
    "CLIP_GENERATION",
    "VIDEO_RENDERING",
    "CAPTION_RENDERING",
    "AUDIO_ENHANCEMENT",
    "QUALITY_CHECK",
    "AUTO_REPAIR",
    "AWAITING_REVIEW",
    "APPROVED",
    "PUBLISHING",
    "SCHEDULED",
    "PUBLISHED",
    "COMPLETED",
    "FAILED",
    "CANCELLED",
)
CLIP_STATES = _labels(
    "DRAFT",
    "RENDERING",
    "QA_FAILED",
    "QA_PASSED",
    "AWAITING_REVIEW",
    "APPROVED",
    "REJECTED",
    "PUBLISHED",
    "ARCHIVED",
)
JOB_STATUSES = _labels(
    "PENDING", "RUNNING", "SUCCEEDED", "FAILED", "RETRYING", "CANCELLED", "DEAD_LETTER"
)
JOB_STAGES = _labels("transcription", "render", "analysis", "ingest", "publish")
MOMENT_CATEGORIES = _labels(
    "hook",
    "surprising_fact",
    "educational",
    "business_insight",
    "motivational",
    "funny",
    "emotional_story",
    "debate",
    "opinion",
    "important_question",
    "unexpected_answer",
    "tutorial",
    "memorable_conclusion",
    "reaction",
    "other",
)


def validated_choice(value: str | None, allowed: frozenset[str], *, field: str) -> str | None:
    """Return the canonical label for `value`, or raise a 422 listing the accepted options.

    Matching ignores case on purpose. The product uses uppercase labels for clip states and
    lowercase ones for moment categories, so `?state=draft` is the mistake a user (or a frontend
    built from the docs) actually makes; rejecting it with a list of options would be pedantic
    when the intent is unambiguous. The *canonical* label is returned, because that is what
    PostgreSQL compares against.

    Without this validation a mistyped filter reached PostgreSQL, which raised
    `InvalidTextRepresentation` for the enum and turned a client error into a 500.
    """
    if value is None or value == "":
        return None
    canonical = {label.lower(): label for label in allowed}
    resolved = canonical.get(value.lower())
    if resolved is None:
        options = ", ".join(sorted(allowed))
        raise ApiError(
            "invalid_filter",
            f"unknown {field} '{value}'; expected one of: {options}",
            status_code=422,
        )
    return resolved


# Resolved by searching upwards rather than a fixed depth: in the image the source lives at
# `/app/app/...`, where `parents[4]` does not exist and raised IndexError while this module was
# being imported — so the API could not start at all.
_DEFAULT_TEMPLATE_DIR = REPO_ROOT / "config" / "templates"


def template_keys(settings: Settings) -> frozenset[str]:
    """The template keys that actually exist on disk.

    Renders silently fall back to a default when a key is missing, so accepting an arbitrary key
    at project creation let a user build a project whose chosen caption style could never be
    applied. The list is read from the configured directory (absolute, or resolved against the
    repository root so a container and a dev shell agree).
    """
    directory = Path(settings.template_dir)
    if not directory.is_absolute():
        candidate = REPO_ROOT / directory
        directory = candidate if candidate.is_dir() else directory
    try:
        return frozenset(p.stem for p in directory.glob("*.yaml"))
    except OSError:  # pragma: no cover - unreadable directory is a deploy problem
        return frozenset()


def role_satisfies(role: str, min_role: Role) -> bool:
    """Whether `role` meets `min_role`.

    An unknown minimum role is a programming error and raises rather than resolving to rank 0
    (which would silently let every member through).
    """
    if min_role not in ROLE_RANK:
        raise ValueError(f"unknown minimum role {min_role!r}; expected one of {sorted(ROLE_RANK)}")
    return ROLE_RANK.get(role, 0) >= ROLE_RANK[min_role]


def workspace_access(
    workspace_id: uuid.UUID,
    auth_ctx: AuthDep,
    db: DbDep,
    min_role: Role = "viewer",
) -> WorkspaceContext:
    """Resolve membership and enforce the minimum role.

    Non-members get 404 (not 403) so the API does not confirm that a workspace exists. A member
    whose role cannot be resolved is denied rather than defaulted to `viewer`: default-allow is
    how an authorization bug becomes a breach.
    """
    repo = WorkspaceRepository(db)
    workspace = repo.get_for_user(workspace_id=workspace_id, user_id=auth_ctx.user.id)
    if workspace is None:
        raise NotFoundError("workspace", workspace_id)
    role = repo.role_of(workspace_id=workspace_id, user_id=auth_ctx.user.id)
    if not role:
        raise ApiError("forbidden", "workspace membership could not be resolved", status_code=403)
    if not role_satisfies(role, min_role):
        raise ApiError(
            "forbidden",
            f"this action requires the '{min_role}' role (you are '{role}')",
            status_code=403,
        )
    return WorkspaceContext(workspace=workspace, role=role, user=auth_ctx.user)
