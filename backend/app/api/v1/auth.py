"""Authentication endpoints (docs/openapi.json: /auth/*)."""

from __future__ import annotations

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import BaseModel, EmailStr, Field

from app.api.deps import (
    ApiError,
    Auth0ValidatorDep,
    AuthDep,
    AuthServiceDep,
    CSRFDep,
    IpRateLimit,
    SettingsDep,
)
from app.api.schemas import UserOut, workspace_memberships
from app.db.repositories import WorkspaceRepository
from app.services.auth import AuthError
from app.services.auth0 import Auth0Error

router = APIRouter(prefix="/auth", tags=["Auth"])

SESSION_COOKIE = "ac_session"
# The session row stores only a digest of the CSRF token, so the server cannot re-issue a token it
# has already forgotten. A second, *readable* cookie carries the token itself, which makes the
# double-submit pattern survive a page reload. The cookie is not an authority: it is never trusted
# on its own, it is only ever compared against the header and against the stored digest.
CSRF_COOKIE = "ac_csrf"

# Login and registration are unauthenticated, so they are limited per client IP. Without this a
# single host can spray passwords (one guess per account) at full request rate.
_AUTH_RATE_LIMIT = IpRateLimit(
    "auth", limit_setting="rate_limit_auth_per_minute", window_seconds=60
)


class RegisterRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=10, max_length=128)
    display_name: str = Field(min_length=1, max_length=80)
    workspace_name: str | None = Field(default=None, max_length=120)


class LoginRequest(BaseModel):
    email: EmailStr
    password: str = Field(min_length=1, max_length=1024)


class SessionResponse(BaseModel):
    user: UserOut
    csrf_token: str
    expires_at: str


def _set_session_cookie(response: Response, settings, token: str) -> None:  # noqa: ANN001
    response.set_cookie(
        key=settings.session_cookie_name,
        value=token,
        httponly=True,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.session_ttl_hours * 3600,
    )


def _set_csrf_cookie(response: Response, settings, token: str) -> None:  # noqa: ANN001
    """Publish the CSRF token so a reloaded page can keep sending it.

    Deliberately not HttpOnly: the browser must be able to read it. That is safe because the token
    grants nothing by itself — a request without it fails, and a request with it from another origin
    cannot read this value under the same-origin policy.
    """
    response.set_cookie(
        key=CSRF_COOKIE,
        value=token,
        httponly=False,
        secure=settings.session_cookie_secure,
        samesite="lax",
        path="/",
        max_age=settings.session_ttl_hours * 3600,
    )


def _session_payload(auth: AuthServiceDep, result) -> SessionResponse:  # noqa: ANN001
    memberships = workspace_memberships(
        WorkspaceRepository(auth.db).list_for_user(user_id=result.user.id)
    )
    return SessionResponse(
        user=UserOut.from_model(result.user, memberships),
        csrf_token=result.csrf_token,
        expires_at=result.expires_at.isoformat(),
    )


@router.post(
    "/register",
    status_code=status.HTTP_201_CREATED,
    response_model=SessionResponse,
    summary="Register",
    dependencies=[Depends(_AUTH_RATE_LIMIT)],
)
def register_user(
    payload: RegisterRequest,
    request: Request,
    response: Response,
    auth: AuthServiceDep,
    settings: SettingsDep,
) -> SessionResponse:
    """Create an account and its first workspace, then start a session."""
    try:
        result = auth.register(
            email=str(payload.email),
            password=payload.password,
            display_name=payload.display_name,
            workspace_name=payload.workspace_name,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        auth.db.commit()  # persist the audit entry even on failure
        raise ApiError(exc.code, exc.detail, status_code=exc.status_code) from exc

    auth.db.commit()
    _set_session_cookie(response, settings, result.session_token)
    _set_csrf_cookie(response, settings, result.csrf_token)
    return _session_payload(auth, result)


@router.post(
    "/login",
    response_model=SessionResponse,
    summary="Login",
    dependencies=[Depends(_AUTH_RATE_LIMIT)],
)
def login_user(
    payload: LoginRequest,
    request: Request,
    response: Response,
    auth: AuthServiceDep,
    settings: SettingsDep,
) -> SessionResponse:
    try:
        result = auth.login(
            email=str(payload.email),
            password=payload.password,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        auth.db.commit()  # persist the failed-login audit entry
        headers: dict[str, str] = {}
        retry_after = getattr(exc, "retry_after_seconds", None)
        if retry_after:
            headers["Retry-After"] = str(retry_after)
        raise ApiError(exc.code, exc.detail, status_code=exc.status_code, headers=headers) from exc

    auth.db.commit()
    _set_session_cookie(response, settings, result.session_token)
    _set_csrf_cookie(response, settings, result.csrf_token)
    return _session_payload(auth, result)


@router.post("/logout", status_code=status.HTTP_204_NO_CONTENT, summary="Logout")
def logout_user(
    request: Request,
    response: Response,
    auth: AuthServiceDep,
    auth_ctx: AuthDep,
    _csrf: CSRFDep,
    settings: SettingsDep,
) -> Response:
    """Revoke the session server-side. Clearing the cookie alone is not logout."""
    auth.logout(token=auth_ctx.session_token, ip=request.client.host if request.client else None)
    auth.db.commit()
    response.delete_cookie(settings.session_cookie_name, path="/")
    response.delete_cookie(CSRF_COOKIE, path="/")
    response.status_code = status.HTTP_204_NO_CONTENT
    return response


@router.get("/me", response_model=UserOut, summary="Get Me")
def get_me(
    request: Request,
    response: Response,
    auth_ctx: AuthDep,
    auth: AuthServiceDep,
    settings: SettingsDep,
) -> UserOut:
    """The signed-in user, refreshing the readable CSRF cookie on the way past.

    `/auth/me` is what a reloaded page calls to find out who it is. The server keeps only a digest
    of the CSRF token, so it cannot hand the token back — the readable cookie carries it instead,
    and this refresh keeps that cookie's lifetime in step with the session's.
    """
    memberships = workspace_memberships(
        WorkspaceRepository(auth.db).list_for_user(user_id=auth_ctx.user.id)
    )
    # A request authenticated by an Auth0 access token has no session row, hence no CSRF digest:
    # there is nothing to rotate and no cookie-authenticated surface to protect on this path.
    if settings.csrf_enabled and auth_ctx.session_row is not None:
        existing = request.cookies.get(CSRF_COOKIE)
        if existing and auth.verify_csrf(auth_ctx.session_row, existing):
            # Normal path: keep the token the page already holds, just extend its lifetime.
            _set_csrf_cookie(response, settings, existing)
        else:
            # The cookie is missing or does not match this session (a reload after storage was
            # cleared, a cookie dropped by a proxy, or a session restored from another tab).
            # Re-issuing nothing left the UI in a state where every mutating call returned 403
            # until the user signed out — an unrecoverable loop with no hint of the cause.
            token = auth.rotate_csrf(auth_ctx.session_row)
            _set_csrf_cookie(response, settings, token)
            auth.db.commit()
    return UserOut.from_model(auth_ctx.user, memberships)


# --------------------------------------------------------------------------- auth0
#
# The browser performs the Authorization Code + PKCE flow itself (SPA) and receives an access token.
# It then posts that token here, once, to obtain the session cookie the rest of the UI already
# knows how to use. Two consequences worth stating:
#
#   * no client secret is used or needed — PKCE replaces it for public clients;
#   * the access token is verified server-side before any account is created or linked, so posting a
#     forged token achieves nothing beyond a 401.
#
# Sending the token in the request body (not a URL) keeps it out of server logs and browser history.


class Auth0ConfigResponse(BaseModel):
    """What the SPA needs to start a sign-in. Public by design — these values are not secrets.

    `client_secret`, `AUTH0_SECRET` and Management API credentials are deliberately absent, and
    will never be added here: this response is served to every browser.
    """

    enabled: bool
    domain: str | None = None
    client_id: str | None = None
    audience: str | None = None
    issuer: str | None = None
    callback_url: str | None = None
    logout_url: str | None = None
    # True when local email/password login should stay visible alongside the provider.
    allow_local: bool = True


class Auth0ExchangeRequest(BaseModel):
    # Bounded to keep a hostile client from making the server do arbitrarily large work.
    access_token: str = Field(min_length=20, max_length=4096)


@router.get(
    "/auth0/config",
    response_model=Auth0ConfigResponse,
    summary="Get Auth0 Config",
    dependencies=[Depends(_AUTH_RATE_LIMIT)],
)
def auth0_config(settings: SettingsDep) -> Auth0ConfigResponse:
    """Public runtime configuration for the sign-in page.

    The frontend needs the tenant domain and client id to build an authorize URL. They are read at
    request time rather than baked into the bundle at build time, so one image can be deployed
    against several tenants without a rebuild.
    """
    return Auth0ConfigResponse(
        enabled=settings.auth0_configured,
        domain=settings.auth0_issuer or None,
        client_id=settings.auth0_client_id,
        audience=settings.auth0_audience,
        issuer=settings.auth0_issuer or None,
        callback_url=settings.auth0_callback_url,
        logout_url=settings.auth0_logout_url,
        allow_local=settings.auth_mode != "auth0",
    )


@router.post(
    "/auth0/exchange",
    response_model=SessionResponse,
    summary="Exchange Auth0 Token",
    dependencies=[Depends(_AUTH_RATE_LIMIT)],
)
def auth0_exchange(
    payload: Auth0ExchangeRequest,
    request: Request,
    response: Response,
    auth: AuthServiceDep,
    validator: Auth0ValidatorDep,
    settings: SettingsDep,
) -> SessionResponse:
    """Verify an Auth0 access token and start an application session for its subject.

    This is the single point where the provider's identity enters the application. Everything
    after it — the cookie, CSRF, workspace scoping — is identical to the local flow, so there is
    no second authorization path to keep in sync.
    """
    if not settings.auth0_configured:
        raise ApiError(
            "auth0_not_configured",
            "this deployment does not have Auth0 configured",
            status_code=503,
        )
    try:
        identity = validator.verify(payload.access_token)
    except Auth0Error as exc:
        raise ApiError(
            exc.code,
            exc.detail,
            status_code=exc.status_code,
            headers={"WWW-Authenticate": "Bearer"},
        ) from exc

    try:
        result = auth.login_with_identity(
            identity,
            ip=request.client.host if request.client else None,
            user_agent=request.headers.get("user-agent"),
        )
    except AuthError as exc:
        auth.db.commit()  # keep the refusal in the audit log
        raise ApiError(exc.code, exc.detail, status_code=exc.status_code) from exc

    auth.db.commit()
    _set_session_cookie(response, settings, result.session_token)
    _set_csrf_cookie(response, settings, result.csrf_token)
    return _session_payload(auth, result)
