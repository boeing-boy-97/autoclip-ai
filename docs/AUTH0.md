# Auth0 setup

This document describes how to connect AutoClipper AI to an Auth0 tenant. It is written to be
followed top to bottom by someone who has never seen this codebase, and it deliberately contains
**no example tenant values**: a fabricated `*.auth0.com` domain in a setup guide is how people end
up debugging a 404 against a tenant that was never created.

> **Nothing in this repository is connected to an Auth0 tenant.** The integration is implemented
> and tested against a locally generated key pair and a local JWKS server. Until you create a
> tenant and fill in the values below, `AUTH_MODE` stays `local` and the built-in email/password
> login is what runs.

---

## 1. What the integration is (and is not)

Auth0 becomes the **identity provider**: it proves who a person is. This application stays the
**authorization authority**: every project, clip, job, and workspace permission is decided from
this database, exactly as before.

```
browser ──1. /authorize (Authorization Code + PKCE)──▶ Auth0
   ▲                                                     │
   └──2. redirect /callback?code=…&state=…◀──────────────┘
        │
        ├─3. POST /oauth/token (code + code_verifier) ──▶ Auth0   ← returns access_token
        │
        └─4. POST /api/v1/auth/auth0/exchange {access_token} ──▶ this API
                                                                  │ verifies RS256 + iss + aud + exp
                                                                  │ links/creates the local user
                                                                  └▶ HttpOnly session cookie
```

The browser never holds a token that grants access to this API for longer than the exchange call.
After step 4 it has the same `ac_session` cookie the password login issues, so every existing
route, permission check, and CSRF rule keeps working unchanged.

**Why there is no client secret in the browser.** The frontend is a public client. Anything it
holds is readable by whoever runs it. PKCE replaces the secret with a one-time proof that the
browser that redeems the code is the browser that requested it.

---

## 2. Create the Auth0 application

In the Auth0 dashboard, for the tenant you will use:

1. **Applications → Create Application**
   - Name: `AutoClipper AI` (or your deployment's name)
   - Type: **Single Page Web Applications**
2. Open the application's **Settings** tab and set:
   - **Allowed Callback URLs** — where the browser returns after sign-in. Must match
     `AUTH0_CALLBACK_URL` exactly, including scheme and port:
     ```
     http://localhost:3000/callback
     https://app.your-domain.example/callback
     ```
   - **Allowed Logout URLs** — where the browser returns after sign-out. Must match
     `AUTH0_LOGOUT_URL`:
     ```
     http://localhost:3000/
     https://app.your-domain.example/
     ```
   - **Allowed Web Origins** — the origin only, no path:
     ```
     http://localhost:3000
     https://app.your-domain.example
     ```
   - **Refresh Token Rotation**: enabled (see §6)
3. Copy the **Client ID**. There is no Client Secret to copy — a SPA does not have one. If you find
   one in the UI, that is the tenant's default app, not this one.

A mismatch in any of these three URLs produces a provider-side error page naming the value it
received (`Callback URL mismatch`). That error comes from Auth0, not from this application, and it
means the dashboard value and the environment variable disagree.

---

## 3. Create the API (resource server)

**Applications → APIs → Create API**

- Name: `AutoClipper API`
- **Identifier**: a URL that identifies this API. It is an identifier, not an address; nothing is
  called at it. Convention is `https://api.your-domain.example`.
- Signing algorithm: **RS256**

This identifier becomes the `aud` claim of every access token, and must equal `AUTH0_AUDIENCE`.
A token issued for a different API of the same tenant will be rejected — that check is what stops
a token minted for some other service from being replayed here.

Then, on the API's **Permissions** tab, add the scopes this application understands:

| Scope | Meaning |
|---|---|
| `read:workspaces` | List and read workspaces the user belongs to |
| `write:projects` | Create and modify projects, sources, and clips |
| `run:analysis` | Start analysis and rendering jobs |
| `admin:platform` | Reserved for the platform-admin endpoints in §7 |

> Scopes are **not** the authorization decision for data access. Ownership and workspace roles are
> enforced in the backend from this database (see §7). Scopes exist so the provider can express
> what a client *asked for*, and so a future API surface can be narrower than the SPA's.

---

## 4. Configure the connection(s)

**Authentication → Database → Create DB Connection** gives you a username/password login hosted by
Auth0, which is the closest equivalent of the login this app previously handled itself. Enable
"Require email verification" there so that a first sign-in can safely adopt an existing account
(§5).

Social or enterprise connections (Google, SAML, OIDC) are configured the same way and need no
application changes: the subject (`sub`) is what identifies a user, and it is stable across
renames and email changes.

**Universal Login** is enabled by default and is what the SPA redirects to. Customising its
appearance is a dashboard task and does not affect this codebase.

---

## 5. How existing accounts are handled

The first time a person signs in through Auth0, the backend decides what to do with them:

| Situation | Result |
|---|---|
| `sub` already linked to an account | That account is used. Email changes at the provider do not create a second account. |
| Email matches a local account **and** the provider says the email is verified | The account is adopted (linked). All existing projects and workspaces are kept. |
| Email matches a local account **but is not verified** | Sign-in is refused with `email_unverified`. The provider is not trusted to hand over an account it will not vouch for. |
| No matching account | A new account and its first workspace are created. No password is stored. |
| Account suspended or deleted | Refused with `account_inactive` / `403`, regardless of a valid token. |

Adoption writes an `auth.auth0_link` audit entry naming the account, so a support engineer can see
when and how a local account became provider-backed.

An account created through Auth0 has `password_hash = NULL`. Attempting a password login on such an
account returns the same generic `invalid_credentials` as a wrong password, with a dummy hash
evaluation first so response timing does not reveal which accounts are provider-only.

---

## 6. Sessions, expiry, and refresh

- The application's own session is the `ac_session` cookie, `HttpOnly`, `SameSite=Lax`, `Secure`
  when `SESSION_COOKIE_SECURE=true` (required in production). Its lifetime is `SESSION_TTL_HOURS`.
- The Auth0 access token is short-lived and is used exactly once, at `/auth/auth0/exchange`.
- With **Refresh Token Rotation** enabled, a silent re-authentication can be added later without
  changing the API: the SPA would obtain a fresh access token and call `/auth/auth0/exchange`
  again. This is deliberately **not** implemented yet — it requires re-running the full PKCE flow
  and has not been tested against a real tenant, and shipping an untested refresh path in an auth
  flow is worse than not having one.
- When the session expires, the API answers `401`. The frontend treats any `401` from
  `/auth/me` as "anonymous" and shows the sign-in page; other calls surface a session-expired
  message.
- Signing out revokes the session server-side **and** redirects through Auth0's `/v2/logout`, so the
  provider session ends too. Without the second step, a shared computer appears to ignore the
  logout: the next `/authorize` completes silently from the remaining Auth0 cookie.

---

## 7. Roles and platform administration

There are two layers, and only one of them can be granted by a person:

1. **Workspace roles** (`owner` / `admin` / `editor` / `viewer`) — unchanged. Stored in
   `workspace_members`, assigned by workspace owners, enforced by `workspace_access()`.
2. **Platform administrator** — a single flag, `users.is_platform_admin`.

Platform administration is decided **only** by `AUTH0_ADMIN_SUBS`, a comma-separated list of
provider subjects in the server's environment:

```
AUTH0_ADMIN_SUBS=auth0|64f1c2…,google-oauth2|10345…
```

- It is never read from a request body, a query string, a JWT claim, `app_metadata`, or
  `user_metadata`. A token that claims `roles: ["admin"]` is ignored — the test suite asserts this.
- The flag is re-derived from that list on every authenticated request, so removing someone from
  the variable revokes their rights immediately; no database edit is required.
- There is no endpoint anywhere that promotes a user. Administrators cannot create other
  administrators from the UI.

To find a subject: sign the person in and read `/api/v1/auth/me` as an administrator, or look them
up in Auth0's **User Management → Users**; the `sub` is shown at the top of the user's page.

Administrators get `/api/v1/admin/stats`, `/api/v1/admin/users`, and the ability to suspend or
reinstate a non-administrator account. Every admin route answers `403` to everyone else.

---

## 8. Environment variables

Only these variables are read. Set them on the **API** process; the frontend needs none of them
(the public ones arrive from `/api/v1/auth/auth0/config` at runtime).

| Variable | Required | What it is |
|---|---|---|
| `AUTH_MODE` | – | `local` (default) or `auth0`. While `local`, the provider is never contacted. |
| `AUTH0_DOMAIN` | yes (auth0) | Bare tenant host, e.g. `my-tenant.eu.auth0.com`. No scheme, no trailing slash. |
| `AUTH0_CLIENT_ID` | yes (auth0) | The SPA application's Client ID. Public by design. |
| `AUTH0_AUDIENCE` | yes (auth0) | The API Identifier from §3. Becomes the required `aud`. |
| `AUTH0_CALLBACK_URL` | recommended | Must equal an Allowed Callback URL. Defaults to `<origin>/callback`. |
| `AUTH0_LOGOUT_URL` | recommended | Must equal an Allowed Logout URL. |
| `AUTH0_WEB_ORIGIN` | no | The SPA origin, when it differs from the API's. |
| `AUTH0_ADMIN_SUBS` | no | Comma-separated administrator subjects (§7). |
| `AUTH0_LEEWAY_SECONDS` | no | Clock-skew tolerance for `exp`/`nbf`. Default `30`. |
| `AUTH0_CLIENT_SECRET` | no | **Server-only.** Only for a Management API (M2M) client. Never `NEXT_PUBLIC_`. |
| `SESSION_COOKIE_SECURE` | production | Must be `true`; preflight refuses to start otherwise. |

The API **refuses to boot** when `AUTH_MODE=auth0` and a required value is missing, listing exactly
which ones. It does not fall back to local authentication: a half-configured tenant that silently
keeps checking passwords is the failure mode most likely to go unnoticed.

---

## 9. Running locally

```bash
# 1. Configure the API
cp .env.example .env
# edit .env:  AUTH_MODE=auth0, AUTH0_DOMAIN, AUTH0_CLIENT_ID, AUTH0_AUDIENCE
#             AUTH0_CALLBACK_URL=http://localhost:3000/callback
#             AUTH0_LOGOUT_URL=http://localhost:3000/
#             AUTH0_ADMIN_SUBS=<your own sub, found after first sign-in>

# 2. Apply migrations (adds the Auth0 identity columns)
cd backend && alembic upgrade head && cd ..

# 3. Start the stack
./ops/scripts/dev.sh
```

Then open <http://localhost:3000/login> and choose **Continue with Auth0**. You will be redirected
to your tenant's Universal Login, and returned to `/callback`, which trades the code for a session
and sends you to the dashboard.

If the callback shows "Sign-in failed", the message comes from the provider or from the exchange,
not from a generic handler: `Callback URL mismatch` means §2's URLs and `.env` disagree; a `401`
means the token failed signature/issuer/audience validation; `auth0_not_configured` means the API
did not receive its variables.

---

## 10. Deploying

1. Set the variables from §8 on the API service. On a platform with a managed secret store, put
   `AUTH0_CLIENT_SECRET` there and never in an image.
2. Set `SESSION_COOKIE_SECURE=true` and terminate TLS at the edge. The API sends
   `Strict-Transport-Security` when that flag is on.
3. Add the production URLs from §2 to the Auth0 application **before** deploying, or the first
   sign-in in production fails with a callback mismatch.
4. Run `alembic upgrade head` as part of the release. Migration `0002_auth0_identity` is additive
   and safe to run while the old version is still serving traffic; it only adds nullable columns,
   an index, and relaxes `password_hash NOT NULL`.
5. Deploy the frontend. It reads the tenant at runtime from `/auth/auth0/config`, so the same image
   works against staging and production tenants without a rebuild.

### Rolling back

`AUTH_MODE=local` restores the password login immediately and leaves every provider-created
account intact (they simply cannot sign in with a password, because they have none).
`alembic downgrade 0001_baseline` removes the Auth0 columns, but **refuses** if any account exists
without a password — deliberately, because silently deleting those accounts would delete every
project they own. The error message says so.

---

## 11. Verifying it works

Without a real tenant, the integration's behaviour is covered by
`backend/tests/integration/test_auth0.py` (40 tests) which generates an RSA key pair, serves a real
JWKS endpoint, and signs real tokens. It covers expiry, audience and issuer mismatch, algorithm
confusion, key rotation, account adoption, unverified-email refusal, duplicate prevention,
cross-user isolation, admin gating, CSRF, and token non-leakage.

With a real tenant, check in this order:

1. `GET /api/v1/auth/auth0/config` returns your domain and client id, `enabled: true`.
2. Signing in lands on `/dashboard` with your name and avatar in the sidebar.
3. `GET /api/v1/auth/me` returns 200 and your email.
4. Signing out returns you to the login page, and signing in again asks for credentials rather
   than completing silently — that proves the provider session was ended.
5. Suspend a test account from an admin session; that account's next request returns `401`.

---

## 12. Troubleshooting

| Symptom | Cause |
|---|---|
| `auth0_not_configured` on boot | `AUTH_MODE=auth0` and a required variable is missing; the boot log lists them. |
| `Callback URL mismatch` page (Auth0's) | §2's Allowed Callback URLs ≠ `AUTH0_CALLBACK_URL`. |
| `invalid_token` — "issued for a different audience" | `AUTH0_AUDIENCE` ≠ the API Identifier in §3. |
| `invalid_token` — "issued by another issuer" | `AUTH0_DOMAIN` has a scheme/path/trailing slash, or points at another tenant. |
| `token_expired` | The code was exchanged long after the redirect. Check the browser clock. |
| `email_unverified` | An account exists for that email and the connection is not requiring verification. Enable it in §4, or verify the address. |
| `auth0_unknown_key` | The token names a key the tenant does not publish — usually a token from another tenant. |
| `auth0_keys_unavailable` (503) | The API could not reach `https://<domain>/.well-known/jwks.json`. Check egress and DNS. |
| Loop back to `/login` after signing in | The exchange failed; check the API log for the exact `401` code. |
