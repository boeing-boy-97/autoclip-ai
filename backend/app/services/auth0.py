"""Auth0 token verification and user synchronisation.

This module is the *only* place an Auth0 access token is trusted. Everything downstream works with
a local `User` row and a `Session`, exactly as the local-password flow does, so the authorization
code (workspace membership, per-resource scoping, CSRF) is unchanged and cannot drift between the
two providers.

What is verified before a token is accepted, and why each check exists:

* **Signature** — RS256 against the tenant's JWKS. `alg` is pinned: accepting the `alg` header at
  face value is the `alg=none`/HS256-confusion class of bug, so the header is compared against an
  allow-list rather than used to select the verifier.
* **Issuer** — must equal `https://<AUTH0_DOMAIN>`. Prevents a token minted by another tenant from
  being replayed at this one.
* **Audience** — must contain `AUTH0_AUDIENCE` (the API identifier). Without it, a token issued for
  some other API of the same tenant would be accepted here.
* **Expiry / not-before** — with a small, configured leeway for clock skew. A token with no `exp` is
  refused, because "forever" is never a valid credential lifetime.
* **Subject** — must be present; it is the identity this module maps onto a local account.

JWKS handling: keys are cached in process with an expiry, and an unknown `kid` triggers exactly one
forced refetch. Tenants rotate signing keys, and a validator that only fetched keys at boot would
start rejecting every token at the next rotation; a validator that refetched on *every* unknown
`kid` would let an attacker turn token validation into an outbound-request amplifier. One forced
refetch per unknown `kid`, rate-limited by the cache TTL, is the balance Auth0 documents.

Secrets: no client secret, management credential or signing secret is read by anything that runs in
the browser. The SPA uses Authorization Code + PKCE and holds only an access token in memory; the
same token is sent as a bearer credential to this API, which is what this module verifies.
"""

from __future__ import annotations

import contextlib
import threading
import time
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from typing import Any

import httpx
import jwt
from jwt import InvalidTokenError

from app.core.config import Settings
from app.db.models import User

# Only asymmetric algorithms. `none` and the HMAC family are deliberately absent: the token header
# selects nothing here, it is compared against this set.
_ALLOWED_ALGORITHMS: tuple[str, ...] = ("RS256",)

# JWKS entries are refreshed at most this often on a key miss. Auth0 publishes a long cache-control;
# a short local TTL keeps rotation latency bounded without hammering the tenant.
_JWKS_MIN_REFETCH_SECONDS = 30.0
# Upper bound on a cached key set when the response carries no usable cache-control hint.
_JWKS_MAX_CACHE_SECONDS = 3600.0


class Auth0Error(Exception):
    """A token or tenant problem that maps to a 401/500 at the edge."""

    def __init__(self, code: str, detail: str, *, status_code: int = 401) -> None:
        super().__init__(detail)
        self.code = code
        self.detail = detail
        self.status_code = status_code


@dataclass(frozen=True, slots=True)
class Auth0Identity:
    """The claims this application cares about, and nothing else.

    Deliberately not the raw claim set: passing an unvalidated dict around invites code that reads
    `email`/`roles` from it without having checked anything.
    """

    subject: str
    email: str | None
    email_verified: bool
    name: str | None
    picture: str | None
    expires_at: float


# --------------------------------------------------------------------------- JWKS cache


@dataclass
class _KeySet:
    keys: dict[str, Any]
    fetched_at: float
    ttl: float = _JWKS_MAX_CACHE_SECONDS


class JwksCache:
    """Thread-safe JWKS cache with a single-flight refresh on an unknown `kid`."""

    def __init__(self, url: str, *, timeout: float = 5.0) -> None:
        self.url = url
        self.timeout = timeout
        self._lock = threading.Lock()
        self._set: _KeySet | None = None
        self._last_attempt = 0.0
        self._client: httpx.Client | None = None

    # -- public -----------------------------------------------------------------
    def get_key(self, kid: str) -> Any:
        current = self._current()
        if current is not None and kid in current.keys:
            return current.keys[kid]

        # Miss. Refresh once — but not more often than the floor, so a flood of tokens with
        # fabricated `kid` values cannot turn into a flood of outbound requests.
        with self._lock:
            current = self._set
            if current is not None and kid in current.keys:
                return current.keys[kid]
            if time.monotonic() - self._last_attempt < _JWKS_MIN_REFETCH_SECONDS:
                if current is None:
                    raise Auth0Error(
                        "auth0_keys_unavailable",
                        "signing keys are unavailable; retry shortly",
                        status_code=503,
                    )
                raise Auth0Error("auth0_unknown_key", "token signed by an unknown key")
            self._fetch_locked()
            current = self._set
            if current is None or kid not in current.keys:
                raise Auth0Error("auth0_unknown_key", "token signed by an unknown key")
            return current.keys[kid]

    def clear(self) -> None:
        with self._lock:
            self._set = None
            self._last_attempt = 0.0

    # -- internals --------------------------------------------------------------
    def _current(self) -> _KeySet | None:
        current = self._set
        if current is None:
            return None
        if time.monotonic() - current.fetched_at > current.ttl:
            return None
        return current

    def _fetch_locked(self) -> None:
        self._last_attempt = time.monotonic()
        try:
            if self._client is None:
                self._client = httpx.Client(timeout=self.timeout)
            response = self._client.get(self.url)
            response.raise_for_status()
            payload = response.json()
        except httpx.HTTPError as exc:
            raise Auth0Error(
                "auth0_keys_unavailable",
                f"could not fetch signing keys: {type(exc).__name__}",
                status_code=503,
            ) from exc
        except ValueError as exc:
            raise Auth0Error(
                "auth0_keys_unavailable", "signing key set was not valid JSON", status_code=503
            ) from exc

        keys: dict[str, Any] = {}
        for entry in payload.get("keys") or []:
            if not isinstance(entry, dict):
                continue
            kid = entry.get("kid")
            if isinstance(kid, str) and entry.get("kty") == "RSA":
                try:
                    keys[kid] = jwt.algorithms.RSAAlgorithm.from_jwk(entry)
                except (InvalidTokenError, ValueError, TypeError):
                    # A single malformed key must not poison the whole set.
                    continue
        if not keys:
            raise Auth0Error(
                "auth0_keys_unavailable",
                "the tenant published no usable signing keys",
                status_code=503,
            )

        ttl = _JWKS_MAX_CACHE_SECONDS
        cache_control = response.headers.get("cache-control", "")
        for raw in cache_control.split(","):
            directive = raw.strip()
            if directive.startswith("max-age="):
                with contextlib.suppress(ValueError):
                    ttl = max(
                        _JWKS_MIN_REFETCH_SECONDS,
                        min(_JWKS_MAX_CACHE_SECONDS, float(directive[8:])),
                    )
        self._set = _KeySet(keys=keys, fetched_at=time.monotonic(), ttl=ttl)


# --------------------------------------------------------------------------- validator


class Auth0Validator:
    """Verifies access tokens against one tenant. One instance per process is enough."""

    def __init__(self, settings: Settings, *, keys: JwksCache | None = None) -> None:
        if not settings.auth0_configured:
            raise Auth0Error(
                "auth0_not_configured",
                "AUTH0_DOMAIN, AUTH0_CLIENT_ID and AUTH0_AUDIENCE must be set to use Auth0",
                status_code=503,
            )
        self.settings = settings
        self.issuer = settings.auth0_issuer
        self.audience = settings.auth0_audience or ""
        self.leeway = settings.auth0_leeway_seconds
        self.keys = keys or JwksCache(settings.auth0_jwks_url)

    def verify(self, token: str) -> Auth0Identity:
        """Validate `token` and return the identity it asserts. Raises `Auth0Error`."""
        if not token or token.count(".") != 2:
            # Not a JWT. Refuse before any parsing so a malformed bearer header is a clean 401.
            raise Auth0Error("invalid_token", "the access token is not a JWT")

        try:
            header = jwt.get_unverified_header(token)
        except InvalidTokenError as exc:
            raise Auth0Error("invalid_token", "the access token header could not be read") from exc

        algorithm = header.get("alg")
        if algorithm not in _ALLOWED_ALGORITHMS:
            # Includes `none` and HS256. The message names the algorithm so an operator
            # misconfiguration is diagnosable, but no detail about the token itself leaks.
            raise Auth0Error(
                "invalid_token", f"unsupported token algorithm {algorithm!r}; expected RS256"
            )
        kid = header.get("kid")
        if not isinstance(kid, str) or not kid:
            raise Auth0Error("invalid_token", "the access token has no key id")

        key = self.keys.get_key(kid)

        try:
            claims = jwt.decode(
                token,
                key=key,
                algorithms=list(_ALLOWED_ALGORITHMS),
                audience=self.audience,
                issuer=self.issuer,
                leeway=self.leeway,
                options={
                    "require": ["exp", "iat", "iss", "aud", "sub"],
                    # We verify the signature ourselves above, by key id.
                    "verify_signature": True,
                    "verify_exp": True,
                    "verify_nbf": True,
                    "verify_iat": True,
                    "verify_aud": True,
                    "verify_iss": True,
                },
            )
        except jwt.ExpiredSignatureError as exc:
            raise Auth0Error("token_expired", "the access token has expired") from exc
        except jwt.InvalidAudienceError as exc:
            raise Auth0Error(
                "invalid_token", "the access token was issued for a different audience"
            ) from exc
        except jwt.InvalidIssuerError as exc:
            raise Auth0Error(
                "invalid_token", "the access token was issued by another issuer"
            ) from exc
        except InvalidTokenError as exc:
            # Covers signature mismatch, malformed claims, nbf in the future, missing `exp`.
            raise Auth0Error("invalid_token", "the access token is not valid") from exc

        subject = claims.get("sub")
        if not isinstance(subject, str) or not subject:
            raise Auth0Error("invalid_token", "the access token has no subject")

        return Auth0Identity(
            subject=subject,
            email=claims.get("email") if isinstance(claims.get("email"), str) else None,
            email_verified=bool(claims.get("email_verified", False)),
            name=claims.get("name") if isinstance(claims.get("name"), str) else None,
            picture=claims.get("picture") if isinstance(claims.get("picture"), str) else None,
            expires_at=float(claims.get("exp", 0)),
        )


# --------------------------------------------------------------------------- identity sync


def display_name_for(identity: Auth0Identity) -> str:
    """A non-empty display name, in the order a person would expect it."""
    for candidate in (identity.name, identity.email, identity.subject):
        if candidate and candidate.strip():
            return candidate.strip()[:120]
    return "Member"


def apply_identity(user: User, identity: Auth0Identity, *, admin_subjects: frozenset[str]) -> bool:
    """Reconcile a local row with the provider's claims. Returns True when anything changed.

    Rules, in order of importance:

    * If the row has never been linked, link it (`auth0_sub`) — unless another row already owns
      that subject, which the unique index would reject and which `link_identity` handles by
      finding the owner instead of racing.
    * The provider is authoritative for `email`, `display_name` and `picture_url`; it is *not*
      authoritative for `is_platform_admin`, which is decided only by configuration.
    * An unverified provider email never marks the account verified. Verification could only go
      from false to true here, never back, so a provider hiccup cannot lock someone out.
    """
    changed = False
    if user.auth0_sub is None:
        user.auth0_sub = identity.subject
        changed = True
    if identity.email and user.email != identity.email:
        user.email = identity.email
        changed = True
    name = display_name_for(identity)
    if user.display_name != name:
        user.display_name = name
        changed = True
    if identity.picture and user.picture_url != identity.picture:
        user.picture_url = identity.picture
        changed = True
    if identity.email_verified and user.email_verified_at is None:
        user.email_verified_at = datetime.now(UTC)
        changed = True

    should_be_admin = identity.subject in admin_subjects
    if user.is_platform_admin != should_be_admin:
        user.is_platform_admin = should_be_admin
        changed = True
    return changed


def validate_subject(subject: str) -> str:
    """Guard the one place a provider-controlled string is used as an identity key."""
    if not isinstance(subject, str) or not subject.strip() or len(subject) > 255:
        raise Auth0Error("invalid_token", "the access token subject is not usable")
    return subject.strip()


def synthetic_email(subject: str) -> str:
    """A deterministic, obviously-non-deliverable address for a provider user without one.

    `users.email` is NOT NULL and unique, and some Auth0 connections legitimately return no email
    claim (social or SMS connections). Inventing a plausible address would be a lie, so the value
    is derived from the subject and marked as non-routable with the reserved `.invalid` TLD.
    """
    return f"auth0-{uuid.uuid5(uuid.NAMESPACE_URL, subject)}@users.invalid"
