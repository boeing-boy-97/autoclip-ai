"""Auth0 integration tests.

These tests do not mock the application's auth logic. They stand up what Auth0 stands up —
a real RSA key pair, and a real JWKS endpoint over HTTP — and then exercise the application the way
a browser and a provider would. A token is minted with `jwt.encode`, signed with a private key the
test holds, and verified by the application through the public JWKS URL. If the validator were
bypassed, or if it trusted a claim it should not, one of the negative cases below would fail.

The tenant values are obvious placeholders (`https://tenant.test`) because the real ones do not
exist in this environment and inventing plausible-looking ones would be worse: `tenant.test` can
never resolve, so nothing here can accidentally reach a real tenant.

What is deliberately *not* tested by mocking: the app's own decision to accept or reject a token.
Only the provider is simulated.
"""

from __future__ import annotations

import json
import threading
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import select

TENANT = "tenant.test"
ISSUER = f"https://{TENANT}"
AUDIENCE = "https://api.autoclip.test"
CLIENT_ID = "test-spa-client-id"
ADMIN_SUB = "auth0|platform-admin"


# --------------------------------------------------------------------------- fixtures


@dataclass
class KeyPair:
    private_pem: bytes
    public_jwk: dict
    kid: str


def _make_key(kid: str) -> KeyPair:
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    private_pem = key.private_bytes(
        encoding=serialization.Encoding.PEM,
        format=serialization.PrivateFormat.PKCS8,
        encryption_algorithm=serialization.NoEncryption(),
    )
    jwk = json.loads(jwt.algorithms.RSAAlgorithm.to_jwk(key.public_key()))
    jwk.update({"kid": kid, "use": "sig", "alg": "RS256", "kty": "RSA"})
    return KeyPair(private_pem=private_pem, public_jwk=jwk, kid=kid)


class JwksServer:
    """A real HTTP server publishing one tenant's key set, so the validator's fetch path runs."""

    def __init__(self, keys: list[KeyPair]) -> None:
        self._keys = keys
        self.hits = 0
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                outer.hits += 1
                if not self.path.endswith("/.well-known/jwks.json"):
                    self.send_response(404)
                    self.end_headers()
                    return
                body = json.dumps({"keys": [k.public_jwk for k in outer._keys]}).encode()
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Cache-Control", "public, max-age=600")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args, **kwargs) -> None:  # silence the access log
                return

        self._httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = self._httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self._thread = threading.Thread(target=self._httpd.serve_forever, daemon=True)
        self._thread.start()

    def swap_keys(self, keys: list[KeyPair]) -> None:
        """Simulate a provider key rotation."""
        self._keys = keys

    def stop(self) -> None:
        self._httpd.shutdown()
        self._httpd.server_close()


@pytest.fixture
def signing_key() -> KeyPair:
    return _make_key("key-primary")


@pytest.fixture
def jwks(signing_key: KeyPair) -> Iterator[JwksServer]:
    server = JwksServer([signing_key])
    yield server
    server.stop()


@pytest.fixture
def auth0_env(jwks: JwksServer, monkeypatch) -> Iterator[JwksServer]:
    """Configure the app for a tenant whose JWKS lives on localhost.

    `AUTH0_DOMAIN` is the real tenant host name, so `iss` must match it. Only the *key* URL is
    redirected at the client the validator uses, which is closer to reality than replacing the
    validator itself: everything except DNS resolution runs for real.
    """
    monkeypatch.setenv("AUTH_MODE", "auth0")
    monkeypatch.setenv("AUTH0_DOMAIN", TENANT)
    monkeypatch.setenv("AUTH0_CLIENT_ID", CLIENT_ID)
    monkeypatch.setenv("AUTH0_AUDIENCE", AUDIENCE)
    monkeypatch.setenv("AUTH0_ADMIN_SUBS", ADMIN_SUB)
    monkeypatch.setenv("AUTH0_CALLBACK_URL", "http://localhost:3000/callback")
    monkeypatch.setenv("AUTH0_LOGOUT_URL", "http://localhost:3000/")
    monkeypatch.setenv("AUTH0_LEEWAY_SECONDS", "5")

    from app.core.config import get_settings

    get_settings.cache_clear()

    # Point the JWKS client at the local server, preserving the real cache logic.
    import app.services.auth0 as auth0_mod

    original_init = auth0_mod.JwksCache.__init__

    def _patched_init(self, url: str, *, timeout: float = 5.0) -> None:
        assert url == f"{ISSUER}/.well-known/jwks.json", url
        original_init(self, f"{jwks.base}/.well-known/jwks.json", timeout=timeout)

    monkeypatch.setattr(auth0_mod.JwksCache, "__init__", _patched_init)

    from app.api.deps import reset_auth0_validator

    reset_auth0_validator()
    yield jwks
    reset_auth0_validator()
    get_settings.cache_clear()


def make_token(
    key: KeyPair,
    *,
    sub: str = "auth0|user-1",
    email: str | None = "provider@example.com",
    email_verified: bool = True,
    name: str | None = "Provider User",
    picture: str | None = "https://cdn.example/avatar.png",
    audience: str = AUDIENCE,
    issuer: str = ISSUER,
    expires_in: int = 3600,
    algorithm: str = "RS256",
    kid: str | None = None,
    extra: dict | None = None,
) -> str:
    now = int(time.time())
    claims = {
        "iss": issuer,
        "aud": audience,
        "iat": now,
        "exp": now + expires_in,
        "sub": sub,
        "azp": CLIENT_ID,
        "scope": "openid profile email",
        **(extra or {}),
    }
    if email is not None:
        claims["email"] = email
        claims["email_verified"] = email_verified
    if name is not None:
        claims["name"] = name
    if picture is not None:
        claims["picture"] = picture
    headers = {"kid": kid or key.kid}
    if algorithm == "none":
        return jwt.encode(claims, key=None, algorithm="none", headers=headers)  # type: ignore[arg-type]
    return jwt.encode(claims, key.private_pem, algorithm=algorithm, headers=headers)


@pytest.fixture
def auth0_client(app) -> Iterator:
    from tests.integration.conftest import new_client

    client = new_client(app)
    yield client
    client.close()


def exchange(client, token: str):  # test helper; annotations are noise here
    return client.post("/api/v1/auth/auth0/exchange", json={"access_token": token})


# --------------------------------------------------------------------------- config


class TestAuth0Config:
    def test_config_is_public_and_contains_no_secrets(self, auth0_client, auth0_env):
        resp = auth0_client.get("/api/v1/auth/auth0/config")
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["enabled"] is True
        assert body["domain"] == ISSUER
        assert body["client_id"] == CLIENT_ID
        assert body["audience"] == AUDIENCE
        # Nothing secret may ever appear in a response the browser receives.
        lowered = json.dumps(body).lower()
        for forbidden in ("secret", "private", "client_secret", "api_key"):
            assert forbidden not in lowered

    def test_config_disabled_when_not_configured(self, client):
        """A local-only deployment must report the provider as unavailable, not error."""
        resp = client.get("/api/v1/auth/auth0/config")
        assert resp.status_code == 200
        body = resp.json()
        assert body["enabled"] is False
        assert body["allow_local"] is True


# --------------------------------------------------------------------------- token validation


class TestTokenValidation:
    def test_valid_token_creates_an_account_and_a_session(self, auth0_client, auth0_env):
        token = make_token(auth0_env and _primary(auth0_env))
        resp = exchange(auth0_client, token)
        assert resp.status_code == 200, resp.text
        body = resp.json()
        assert body["user"]["email"] == "provider@example.com"
        assert body["user"]["display_name"] == "Provider User"
        assert body["user"]["workspaces"], "a first sign-in must provision a workspace"
        assert body["csrf_token"]
        # The session cookie must be HttpOnly: it is the credential, and script must not read it.
        set_cookie = resp.headers.get("set-cookie", "")
        assert "ac_session=" in set_cookie
        assert "HttpOnly" in set_cookie or "httponly" in set_cookie

    def test_second_sign_in_reuses_the_same_account(self, auth0_client, auth0_env, db_engine):
        from app.db.models import User

        token = make_token(_primary(auth0_env))
        first = exchange(auth0_client, token)
        assert first.status_code == 200, first.text

        second = exchange(auth0_client, token)
        assert second.status_code == 200, second.text
        assert second.json()["user"]["id"] == first.json()["user"]["id"]

        with db_engine.connect() as conn:
            count = conn.execute(select(User).where(User.email == "provider@example.com")).all()
        assert len(count) == 1, "a returning user must not create a duplicate account"

    def test_expired_token_is_rejected(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), expires_in=-30)
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert resp.json()["code"] == "token_expired"

    def test_token_expiring_within_leeway_is_accepted(self, auth0_client, auth0_env):
        """Clock skew tolerance is real: 2s past expiry is inside the configured 5s leeway."""
        token = make_token(_primary(auth0_env), expires_in=-2)
        assert exchange(auth0_client, token).status_code == 200

    def test_wrong_audience_is_rejected(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), audience="https://some-other-api.test")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert "audience" in resp.json()["detail"].lower()

    def test_wrong_issuer_is_rejected(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), issuer="https://attacker.test")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert "issuer" in resp.json()["detail"].lower()

    def test_token_signed_by_another_key_is_rejected(self, auth0_client, auth0_env):
        """A key that is not in the tenant's published set must never be trusted."""
        stranger = _make_key("key-primary")  # same kid, different key material
        token = make_token(stranger)
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert resp.json()["code"] == "invalid_token"

    def test_alg_none_is_rejected(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), algorithm="none")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert resp.json()["code"] == "invalid_token"

    def test_hs256_token_is_rejected(self, auth0_client, auth0_env):
        """The algorithm-confusion class: an HS256 token must never be accepted by an RS256 API.

        A validator that selects its verifier from the token's own `alg` header will happily check
        an HMAC signature against the tenant's *public* key, which an attacker already has. Pinning
        the algorithm is the defence, and this proves it is in place.
        """
        key = _primary(auth0_env)
        now = int(time.time())
        token = jwt.encode(
            {
                "iss": ISSUER,
                "aud": AUDIENCE,
                "iat": now,
                "exp": now + 600,
                "sub": "auth0|user-1",
            },
            "an-attacker-chosen-shared-secret",
            algorithm="HS256",
            headers={"kid": key.kid},
        )
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert "RS256" in resp.json()["detail"]

    def test_garbage_token_is_rejected(self, auth0_client, auth0_env):
        resp = exchange(auth0_client, "not-a-jwt-at-all-but-long-enough")
        assert resp.status_code == 401

    def test_token_without_subject_is_rejected(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), sub="")
        assert exchange(auth0_client, token).status_code == 401

    def test_token_without_expiry_is_rejected(self, auth0_client, auth0_env):
        key = _primary(auth0_env)
        now = int(time.time())
        token = jwt.encode(
            {"iss": ISSUER, "aud": AUDIENCE, "iat": now, "sub": "auth0|x"},
            key.private_pem,
            algorithm="RS256",
            headers={"kid": key.kid},
        )
        assert exchange(auth0_client, token).status_code == 401


class TestKeyRotation:
    def test_a_rotated_key_is_picked_up_without_a_restart(self, auth0_client, auth0_env):
        """The point of the JWKS cache is that rotation does not require a redeploy."""
        rotated = _make_key("key-rotated")
        auth0_env.swap_keys([rotated])

        token = make_token(rotated, sub="auth0|after-rotation")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 200, resp.text

    def test_unknown_kid_does_not_cause_a_fetch_storm(self, auth0_client, auth0_env):
        """Repeated tokens with a fabricated `kid` must not be an outbound-request amplifier."""
        key = _primary(auth0_env)
        before = auth0_env.hits
        for i in range(5):
            token = make_token(key, kid=f"does-not-exist-{i}")
            assert exchange(auth0_client, token).status_code == 401
        assert auth0_env.hits - before <= 2, (
            f"JWKS was fetched {auth0_env.hits - before} times for 5 bad kids; the refetch floor "
            "is not working"
        )


class TestBearerAccessToProtectedEndpoints:
    def test_access_token_authenticates_api_requests(self, auth0_client, auth0_env):
        """A verified Auth0 token must work as a bearer credential on any protected endpoint."""
        token = make_token(_primary(auth0_env))
        signed_in = exchange(auth0_client, token)
        assert signed_in.status_code == 200, signed_in.text
        workspace_id = signed_in.json()["user"]["workspaces"][0]["id"]

        fresh = auth0_client.app
        from tests.integration.conftest import new_client

        # A brand-new client with no cookies: the token alone must be enough.
        api = new_client(fresh)
        try:
            resp = api.get(
                f"/api/v1/workspaces/{workspace_id}/projects",
                headers={"Authorization": f"Bearer {token}"},
            )
            assert resp.status_code == 200, resp.text
        finally:
            api.close()

    def test_missing_credential_is_a_401(self, auth0_client, auth0_env):
        from tests.integration.conftest import new_client

        api = new_client(auth0_client.app)
        try:
            resp = api.get("/api/v1/admin/stats")
            assert resp.status_code == 401
            assert resp.json()["code"] == "unauthenticated"
        finally:
            api.close()

    def test_invalid_token_is_a_401_not_a_500(self, auth0_client, auth0_env):
        from tests.integration.conftest import new_client

        api = new_client(auth0_client.app)
        try:
            resp = api.get("/api/v1/admin/stats", headers={"Authorization": "Bearer aaa.bbb.ccc"})
            assert resp.status_code == 401
        finally:
            api.close()


# --------------------------------------------------------------------------- account linking


class TestAccountLinking:
    def test_existing_local_account_is_adopted_on_verified_email(
        self, auth0_client, auth0_env, db_engine
    ):
        """A user who registered locally keeps their work when they first sign in through Auth0."""
        from app.db.models import User

        # A pre-existing local account with data, created the way it always was.
        registered = auth0_client.post(
            "/api/v1/auth/register",
            json={
                "email": "existing@example.com",
                "password": "a-very-strong-password",
                "display_name": "Existing User",
                "workspace_name": "Existing Studio",
            },
        )
        assert registered.status_code == 201, registered.text
        existing_id = registered.json()["user"]["id"]
        workspace_id = registered.json()["user"]["workspaces"][0]["id"]

        token = make_token(_primary(auth0_env), sub="auth0|existing", email="existing@example.com")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 200, resp.text
        assert resp.json()["user"]["id"] == existing_id, "must adopt, not duplicate"
        assert resp.json()["user"]["workspaces"][0]["id"] == workspace_id

        with db_engine.connect() as conn:
            rows = conn.execute(select(User).where(User.email == "existing@example.com")).all()
        assert len(rows) == 1

    def test_unverified_email_does_not_hijack_an_existing_account(self, auth0_client, auth0_env):
        """The takeover case: a provider that will not vouch for an address must not be believed."""
        auth0_client.post(
            "/api/v1/auth/register",
            json={
                "email": "victim@example.com",
                "password": "a-very-strong-password",
                "display_name": "Victim",
                "workspace_name": "Victim Studio",
            },
        )
        token = make_token(
            _primary(auth0_env),
            sub="auth0|attacker",
            email="victim@example.com",
            email_verified=False,
        )
        resp = exchange(auth0_client, token)
        assert resp.status_code == 403
        assert resp.json()["code"] == "email_unverified"

    def test_no_password_is_stored_for_a_provider_account(self, auth0_client, auth0_env, db_engine):
        from app.db.models import User

        token = make_token(_primary(auth0_env))
        assert exchange(auth0_client, token).status_code == 200

        with db_engine.connect() as conn:
            row = conn.execute(select(User).where(User.email == "provider@example.com")).one()
        assert row.password_hash is None, "an Auth0 account must never store a password"
        assert row.auth0_sub == "auth0|user-1"

    def test_provider_account_cannot_sign_in_with_a_password(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env))
        assert exchange(auth0_client, token).status_code == 200

        from tests.integration.conftest import new_client

        api = new_client(auth0_client.app)
        try:
            resp = api.post(
                "/api/v1/auth/login",
                json={"email": "provider@example.com", "password": "anything-at-all"},
            )
        finally:
            api.close()
        assert resp.status_code == 401

    def test_account_without_email_gets_a_non_routable_placeholder(
        self, auth0_client, auth0_env, db_engine
    ):
        from app.db.models import User

        token = make_token(_primary(auth0_env), sub="sms|+15551234567", email=None)
        resp = exchange(auth0_client, token)
        assert resp.status_code == 200, resp.text
        with db_engine.connect() as conn:
            row = conn.execute(select(User).where(User.auth0_sub == "sms|+15551234567")).one()
        assert row.email.endswith("@users.invalid")

    def test_profile_changes_at_the_provider_are_synced(self, auth0_client, auth0_env):
        key = _primary(auth0_env)
        first = exchange(auth0_client, make_token(key, name="Old Name"))
        assert first.status_code == 200

        second = exchange(auth0_client, make_token(key, name="New Name"))
        assert second.status_code == 200
        assert second.json()["user"]["display_name"] == "New Name"

    def test_suspended_account_cannot_sign_in(self, auth0_client, auth0_env, db_engine):
        from app.db.models import User

        token = make_token(_primary(auth0_env))
        assert exchange(auth0_client, token).status_code == 200
        with db_engine.begin() as conn:
            conn.execute(select(User).where(User.auth0_sub == "auth0|user-1"))  # sanity: row exists
        from sqlalchemy import update

        with db_engine.begin() as conn:
            conn.execute(
                update(User).where(User.auth0_sub == "auth0|user-1").values(status="suspended")
            )
        resp = exchange(auth0_client, token)
        assert resp.status_code == 403
        assert resp.json()["code"] == "account_inactive"


# --------------------------------------------------------------------------- admin


class TestPlatformAdmin:
    def _sign_in(self, client, jwks_server, sub: str, email: str):
        token = make_token(_primary(jwks_server), sub=sub, email=email)
        resp = exchange(client, token)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_admin_routes_are_forbidden_to_ordinary_users(self, auth0_client, auth0_env):
        self._sign_in(auth0_client, auth0_env, "auth0|nobody", "nobody@example.com")
        resp = auth0_client.get("/api/v1/admin/stats")
        assert resp.status_code == 403
        assert resp.json()["code"] == "forbidden"

    def test_configured_subject_gets_admin_rights(self, auth0_client, auth0_env):
        self._sign_in(auth0_client, auth0_env, ADMIN_SUB, "admin@example.com")
        resp = auth0_client.get("/api/v1/admin/stats")
        assert resp.status_code == 200, resp.text
        assert resp.json()["users"] >= 1

    def test_admin_rights_cannot_be_self_granted_by_a_claim(self, auth0_client, auth0_env):
        """A token that *claims* to be an administrator must not be believed."""
        token = make_token(
            _primary(auth0_env),
            sub="auth0|climber",
            email="climber@example.com",
            extra={
                "roles": ["admin"],
                "permissions": ["admin:*"],
                "https://autoclip.ai/roles": ["admin"],
            },
        )
        assert exchange(auth0_client, token).status_code == 200
        assert auth0_client.get("/api/v1/admin/stats").status_code == 403

    def test_admin_cannot_change_their_own_status(self, auth0_client, auth0_env):
        body = self._sign_in(auth0_client, auth0_env, ADMIN_SUB, "admin@example.com")
        admin_id = body["user"]["id"]
        resp = auth0_client.post(
            f"/api/v1/admin/users/{admin_id}/status",
            json={"status": "suspended", "reason": "self test"},
            headers={"X-CSRF-Token": body["csrf_token"]},
        )
        assert resp.status_code == 403

    def test_suspension_revokes_sessions_immediately(self, auth0_client, auth0_env):
        from tests.integration.conftest import new_client

        admin_body = self._sign_in(auth0_client, auth0_env, ADMIN_SUB, "admin@example.com")

        other = new_client(auth0_client.app)
        try:
            user_body = self._sign_in(other, auth0_env, "auth0|victim", "victim@example.com")
            assert other.get("/api/v1/auth/me").status_code == 200

            resp = auth0_client.post(
                f"/api/v1/admin/users/{user_body['user']['id']}/status",
                json={"status": "suspended", "reason": "abuse"},
                headers={"X-CSRF-Token": admin_body["csrf_token"]},
            )
            assert resp.status_code == 200, resp.text
            assert resp.json()["status"] == "suspended"

            # The suspended user's existing cookie must stop working at once.
            assert other.get("/api/v1/auth/me").status_code == 401
        finally:
            other.close()

    def test_admin_user_list_requires_admin(self, auth0_client, auth0_env):
        self._sign_in(auth0_client, auth0_env, "auth0|nobody2", "nobody2@example.com")
        assert auth0_client.get("/api/v1/admin/users").status_code == 403

    def test_admin_endpoint_needs_csrf_for_cookie_sessions(self, auth0_client, auth0_env):
        self._sign_in(auth0_client, auth0_env, ADMIN_SUB, "admin@example.com")
        target = auth0_client.get("/api/v1/admin/users").json()["items"][0]["id"]
        resp = auth0_client.post(
            f"/api/v1/admin/users/{target}/status",
            json={"status": "suspended"},
            # deliberately no X-CSRF-Token
        )
        assert resp.status_code == 403
        assert "csrf" in resp.json()["detail"].lower()


# --------------------------------------------------------------------------- isolation


class TestCrossUserIsolation:
    """Phase 6, exercised through the provider path rather than the local one.

    The authorization code is shared between providers, but these tests prove the *provider* route
    does not create a shortcut around it: two Auth0 users with two Auth0 sessions cannot reach each
    other's projects, and the failure is a 404 that does not confirm the resource exists.
    """

    def _sign_in(self, client, jwks_server, sub: str, email: str) -> dict:
        token = make_token(_primary(jwks_server), sub=sub, email=email)
        resp = exchange(client, token)
        assert resp.status_code == 200, resp.text
        return resp.json()

    def test_one_users_project_is_invisible_to_another(self, auth0_client, auth0_env):
        from tests.integration.conftest import new_client

        first = self._sign_in(auth0_client, auth0_env, "auth0|one", "one@example.com")
        ws_one = first["user"]["workspaces"][0]["id"]
        created = auth0_client.post(
            f"/api/v1/workspaces/{ws_one}/projects",
            json={"name": "Private Project"},
            headers={"X-CSRF-Token": first["csrf_token"]},
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["id"]

        two_client = new_client(auth0_client.app)
        try:
            second = self._sign_in(two_client, auth0_env, "auth0|two", "two@example.com")
            ws_two = second["user"]["workspaces"][0]["id"]
            assert ws_two != ws_one, "each account must get its own workspace"

            # Reading another tenant's workspace by id must not disclose it.
            resp = two_client.get(f"/api/v1/workspaces/{ws_one}/projects/{project_id}")
            assert resp.status_code == 404, resp.text
            assert project_id not in resp.text

            # Nor may the first user's project id be used under their own workspace.
            resp = two_client.get(f"/api/v1/workspaces/{ws_two}/projects/{project_id}")
            assert resp.status_code == 404, resp.text
        finally:
            two_client.close()

    def test_cross_workspace_write_is_refused(self, auth0_client, auth0_env):
        from tests.integration.conftest import new_client

        first = self._sign_in(auth0_client, auth0_env, "auth0|writer", "writer@example.com")
        ws_one = first["user"]["workspaces"][0]["id"]

        intruder = new_client(auth0_client.app)
        try:
            second = self._sign_in(intruder, auth0_env, "auth0|intruder", "intruder@example.com")
            ws_two = second["user"]["workspaces"][0]["id"]
            resp = intruder.post(
                f"/api/v1/workspaces/{ws_one}/projects",
                json={"name": "Injected"},
                headers={"X-CSRF-Token": second["csrf_token"]},
            )
            assert resp.status_code == 404, resp.text
            assert ws_two != ws_one
        finally:
            intruder.close()

    def test_a_user_cannot_inject_a_foreign_user_id(self, auth0_client, auth0_env):
        """Ownership comes from the verified token, never from anything the client sends."""
        first = self._sign_in(auth0_client, auth0_env, "auth0|a", "a@example.com")
        ws_one = first["user"]["workspaces"][0]["id"]
        # Attempt the classic mass-assignment: claim to be someone else in the body.
        resp = auth0_client.post(
            f"/api/v1/workspaces/{ws_one}/projects",
            json={
                "name": "Spoofed",
                "owner_user_id": "00000000-0000-0000-0000-000000000001",
                "workspace_id": "00000000-0000-0000-0000-000000000002",
                "user_id": "00000000-0000-0000-0000-000000000003",
            },
            headers={"X-CSRF-Token": first["csrf_token"]},
        )
        # Either the extra fields are ignored (201, owned by the caller) or rejected (422).
        assert resp.status_code in (201, 422), resp.text
        if resp.status_code == 201:
            listing = auth0_client.get(f"/api/v1/workspaces/{ws_one}/projects")
            created = next(p for p in listing.json()["items"] if p["id"] == resp.json()["id"])
            assert created["id"] == resp.json()["id"]


class TestNoTokenLeakage:
    def test_token_is_not_echoed_in_the_session_response(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env))
        resp = exchange(auth0_client, token)
        assert resp.status_code == 200
        # The whole response body must not contain the credential it was handed.
        assert token not in resp.text
        assert "access_token" not in resp.text

    def test_token_is_not_echoed_in_an_error(self, auth0_client, auth0_env):
        token = make_token(_primary(auth0_env), audience="https://wrong.test")
        resp = exchange(auth0_client, token)
        assert resp.status_code == 401
        assert token not in resp.text

    def test_session_cookie_is_httponly_and_samesite(self, auth0_client, auth0_env):
        resp = exchange(auth0_client, make_token(_primary(auth0_env)))
        assert resp.status_code == 200
        cookies = resp.headers.get_list("set-cookie")
        session = next(c for c in cookies if c.startswith("ac_session="))
        assert "HttpOnly" in session
        assert "SameSite=lax" in session or "samesite=lax" in session.lower()


class TestJobAttribution:
    """Phase 6: background work must be attributable to the member who requested it."""

    def test_render_job_records_the_requesting_user(self, auth0_client, auth0_env, db_engine):
        from sqlalchemy import select
        from sqlalchemy.orm import Session as DbSession

        from app.db.models import Clip, ProcessingJob, SourceVideo

        token = make_token(_primary(auth0_env))
        body = exchange(auth0_client, token).json()
        user_id = body["user"]["id"]
        workspace_id = body["user"]["workspaces"][0]["id"]

        created = auth0_client.post(
            f"/api/v1/workspaces/{workspace_id}/projects",
            json={"name": "Attribution"},
            headers={"X-CSRF-Token": body["csrf_token"]},
        )
        assert created.status_code == 201, created.text
        project_id = created.json()["id"]

        source_path = (
            Path(__file__).resolve().parents[1] / "fixtures" / "generated" / "talking_30s.mp4"
        )
        if not source_path.exists():
            pytest.skip("media fixture missing")
        uploaded = auth0_client.post(
            f"/api/v1/workspaces/{workspace_id}/projects/{project_id}/sources",
            files={"file": (source_path.name, source_path.read_bytes(), "video/mp4")},
            data={
                "rights_basis": "original",
                "rights_statement": "I recorded this test clip myself.",
            },
            headers={"X-CSRF-Token": body["csrf_token"]},
        )
        assert uploaded.status_code == 201, uploaded.text

        with DbSession(db_engine) as db:
            source = db.scalar(
                select(SourceVideo).where(SourceVideo.project_id == uuid.UUID(project_id))
            )
            clip = Clip(
                workspace_id=uuid.UUID(workspace_id),
                project_id=uuid.UUID(project_id),
                source_video_id=source.id,
                title="Attributed",
                start_ms=0,
                end_ms=2000,
                duration_ms=2000,
                state="DRAFT",
                layout="single_subject",
                template_key="podcast",
            )
            db.add(clip)
            db.commit()
            clip_id = clip.id

        rendered = auth0_client.post(
            f"/api/v1/workspaces/{workspace_id}/clips/{clip_id}/render",
            headers={"X-CSRF-Token": body["csrf_token"]},
        )
        assert rendered.status_code == 201, rendered.text

        with DbSession(db_engine) as db:
            job = db.scalar(
                select(ProcessingJob).where(
                    ProcessingJob.clip_id == clip_id, ProcessingJob.stage == "render"
                )
            )
        assert job is not None, "a render must leave a job row"
        assert job.requested_by_user_id is not None, (
            "the job must record which member requested it; workspace scoping alone does not "
            "answer 'who asked for this'"
        )
        assert str(job.requested_by_user_id) == user_id


# --------------------------------------------------------------------------- helpers


def _primary(server: JwksServer) -> KeyPair:
    """The key the local JWKS currently publishes first."""
    return server._keys[0]


def test_documented_env_vars_exist_in_env_example() -> None:
    """Every Auth0 variable the code reads must be documented for operators."""
    repo = Path(__file__).resolve().parents[3]
    example = (repo / ".env.example").read_text()
    for name in (
        "AUTH_MODE",
        "AUTH0_DOMAIN",
        "AUTH0_CLIENT_ID",
        "AUTH0_AUDIENCE",
        "AUTH0_CALLBACK_URL",
        "AUTH0_LOGOUT_URL",
        "AUTH0_ADMIN_SUBS",
    ):
        assert name in example, f"{name} is not documented in .env.example"
