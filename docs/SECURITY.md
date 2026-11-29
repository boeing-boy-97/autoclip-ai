# Security, privacy and compliance

> Scope: Phase 0 design. Each control names where it is enforced so it can be audited.
> Status legend: **[design]** specified here, **[phase N]** implemented in that phase.

## 1. Authentication

| Control | Decision | Where |
|---|---|---|
| Password hashing | Argon2id, m=64 MiB, t=3, p=4, per-user salt, server-side pepper from env | **[phase 1]** `core/security.py` |
| Password policy | ≥ 10 chars, breached-list check optional, no forced composition rules | **[phase 1]** |
| Sessions | Opaque 256-bit token in `HttpOnly; Secure; SameSite=Lax` cookie; only SHA-256 stored server-side; sliding expiry (`SESSION_TTL_HOURS`) with absolute cap 30 d | **[phase 1]** `sessions` table |
| Session rotation | New session id on login and on privilege change; old id revoked | **[phase 1]** |
| Logout | Revokes server-side row (client cookie deletion alone is not logout) | **[phase 1]** |
| Login throttling | 5 failures/15 min per (email, IP) then exponential lockout; generic error text (no user enumeration) | **[phase 1]** |
| MFA | TOTP field reserved in the login contract | **[phase 8]** |

### 1.1 Auth0 as identity provider (optional, `AUTH_MODE=auth0`)

Auth0 proves *who a person is*; this application remains the authority for *what they may do*. The
local password flow is untouched and still the default.

| Control | Decision | Where |
|---|---|---|
| Flow | Authorization Code + PKCE (S256), public client, no client secret in the browser | `frontend/lib/auth0.ts` |
| Token validation | RS256 pinned (no `alg` trust), `iss`, `aud`, `exp`/`nbf` with configurable leeway, `sub` required | `services/auth0.py` |
| Key rotation | JWKS cached with TTL; an unknown `kid` triggers at most one refetch per floor interval, so validation cannot be turned into an outbound-request amplifier | `services/auth0.py` |
| Account linking | A linked `sub` wins. An unlinked email match is adopted **only** when the provider marks it verified; otherwise `403 email_unverified`. No duplicate accounts (partial unique index on `auth0_sub`) | `services/auth.py` |
| Credentials stored | No password is ever written for a provider account (`password_hash` is NULL). A password attempt on such an account is a generic 401, with a dummy hash evaluation to keep timing flat | `services/auth.py` |
| Session | The access token is exchanged once for the existing `HttpOnly` cookie; it is never put in `localStorage`, and no token is ever written to storage | `frontend/lib/session.tsx` |
| Provider logout | Local revocation **plus** a redirect through `/v2/logout`; skipping the second step makes a shared machine look as if logout did nothing | `frontend/lib/session.tsx` |
| Token transport | Posted in a request body, never a query string, so it cannot reach access logs or browser history | `api/v1/auth.py` |
| Failure mode | `AUTH_MODE=auth0` with a missing variable refuses to boot and names the variable. There is no silent fallback to local authentication | `core/preflight.py` |

### 1.2 Platform administrators

* The only source of truth is `AUTH0_ADMIN_SUBS` — a server-side environment variable.
* It is never read from a request body, query string, JWT claim, `app_metadata`, or `user_metadata`.
  A token that claims `roles: ["admin"]` is ignored, and a test asserts exactly that.
* The flag is re-derived from configuration on every authenticated request, so removal takes effect
  immediately without a database edit.
* No endpoint promotes a user. Administrators cannot change their own status, and cannot modify
  another administrator through the API.

## 2. Authorization

* Roles: `owner > admin > editor > viewer`. Every route declares `min_role`.
* Resolution happens once (`require_workspace_role`), then **every** repository function requires a
  `workspace_id` keyword argument. There is no "get by id alone" helper — the unsafe call doesn't
  type-check, so it can't be reintroduced by accident.
* Cross-workspace access returns **404**, not 403 (no existence oracle).
* Object-level checks are not enough: list endpoints filter in SQL, never in Python after fetching.
* Owner-only: delete workspace, manage members, change budget, connect/disconnect channels.
* `viewer` may read and download; `editor` may create/edit/approve; publishing requires `editor`
  or above **and** the project's publishing mode allows it.

## 3. Upload and media safety

1. Size limit from `MAX_UPLOAD_MB`, enforced by streaming counter (not `Content-Length`, which lies).
2. Extension allowlist **and** declared MIME **and** magic-byte sniff **and** `ffprobe` must agree.
   Mismatch → `415 unsupported_media` with the specific reason.
3. `ffprobe` runs with `-hide_banner -v error`, a wall-clock timeout, and `-protocol_whitelist file`
   to prevent network-protocol SSRF from a crafted container.
4. Corrupt/truncated files rejected at ingest (probe fails or duration inconsistent).
5. SHA-256 computed while streaming; stored for dedupe and audit.
6. Stored under a generated key (`ws/<uuid>/sources/<uuid>.<ext>`); original filename kept only as
   a DB column. Never used to build a path.
7. Files are never served by the API process; only short-lived signed URLs (≤ 600 s) from object
   storage, with `Content-Disposition: attachment` for downloads.
8. Optional re-encode-on-ingest to normalise hostile containers.

## 4. SSRF and remote fetch

Applies to the YouTube-URL path and any metadata (oEmbed) lookup:

* Hostname allowlist: `youtube.com`, `www.youtube.com`, `m.youtube.com`, `youtu.be`, `music.youtube.com`.
* Reject non-HTTPS, userinfo in URL, unusual ports, IP literals, and `localhost`/`.internal`.
* Resolve DNS and reject private/link-local/loopback/metadata ranges (169.254.169.254).
* `max_redirects=0`, timeout 5 s, response size cap 512 KB.
* Video id extracted by regex before any request; only the extracted id is used downstream.

## 5. Content authorization and copyright

* A `rights_declaration` (`basis` + free-text `statement`) is **required** before any source is
  ingested, recorded immutably in `audit_logs` with actor, IP and timestamp.
* A YouTube URL is **not** a media grant. Auto-ingestion of a YouTube URL is only permitted when the
  URL's channel is OAuth-connected to the workspace **and** the video is owned by that channel
  (`owned_channel` basis is then verifiable). Otherwise the user is directed to upload the original.
* **No** downloader, no access-control circumvention, no `yt-dlp`-style indirect retrieval for
  third-party content. This is a product constraint, not a TODO.
* QA "copyright" and "reused content" signals are **risk indicators**. The UI wording is fixed:
  *"Risk indicator — not a legal determination. Adding captions, cropping, music or transitions does
  not change ownership or guarantee platform eligibility."* A copy-lint test enforces this string.
* A report/flag path exists for users to flag content (`POST /api/v1/clips/{id}/report`) and every
  flag is audited.
* YouTube API Services Terms are respected: no scraping, no circumvention, data minimisation, and
  the required data-deletion/revocation handling on disconnect.

## 6. Secrets at rest

| Secret | Storage | Rotation |
|---|---|---|
| OAuth access/refresh tokens | AES-256-GCM ciphertext in `bytea` + `key_version` | re-encrypt on key rotation; revoke + re-consent on suspected compromise |
| `SECRET_KEY` / `SECRET_ENCRYPTION_KEY` / `PASSWORD_PEPPER` | env/secret manager only; boot fails if missing or placeholder-in-prod | documented rotation runbook |
| Provider API keys | env only; never persisted, never logged | operator |
| Signed URLs | derived, expire ≤ 600 s | n/a |

`.env` is gitignored; `.env.example` contains no real values; a CI check greps for high-entropy
strings and known key prefixes (`sk-`, `ya29.`, `AIza`) in tracked files.

## 7. Web hardening

### 7.1 What the implementation actually enforces (2026-11-27)

| Control | Where | Behaviour |
|---|---|---|
| Security headers | `backend/app/main.py` (`security_headers`) | `X-Content-Type-Options: nosniff`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Cross-Origin-Opener-Policy: same-origin`; `Strict-Transport-Security` when `SESSION_COOKIE_SECURE=true` |
| Host allowlist | `TRUSTED_HOSTS` → `TrustedHostMiddleware` | `*` in development; set the real domain(s) in production |
| Docs exposure | `DOCS_ENABLED` | `/docs`, `/redoc`, `/openapi.json` are development conveniences and should be off in production |
| CORS | `CORS_ALLOWED_ORIGINS` | exact origins, credentials on, no wildcard |
| CSRF | `backend/app/api/deps.py:require_csrf` | decided from the credential that authenticated the request: a bearer-only call (no session cookie) is exempt; **cookie + any `Authorization` header still requires the token** |
| Cookies | `backend/app/api/v1/auth.py` | `HttpOnly` session, readable CSRF token, `SameSite=Lax`, `Secure` driven by `SESSION_COOKIE_SECURE` (required `true` in production) |
| Rate limits | `backend/app/core/ratelimit.py` | per-user: uploads/hour, analyses/hour, renders/minute; per-IP: login/register per minute. **Fail-open** on Redis errors, with a warning log |
| Login throttle | `backend/app/services/auth.py:LoginThrottle` | 5 failures per (email, IP) / 15 min; degrades to unthrottled-with-warning if Redis is down, never to a 500 |
| Roles | `backend/app/api/deps.py:role_satisfies` | `viewer < editor < admin < owner`; an unknown role name raises instead of ranking 0. Uploading requires `editor` |
| Secret rotation | `backend/app/core/security.py:SecretBox` | keyring keyed by `key_version`; `SECRET_ENCRYPTION_PREVIOUS_KEYS` keeps old ciphertexts readable during rotation |

`Permissions-Policy` and the nonce-based `Content-Security-Policy` belong to the web tier, which is
the Next.js app (not this API); they are not set here because they would apply to JSON responses.

### 7.2 Known gaps in this area

1. No per-workspace budget enforcement on provider spend yet (`BUDGET_*` settings are read but the
   analysis pipeline does not consult them).
2. Upload throttling is per user only; a per-workspace limit needs the workspace id in the limiter
   key (the dependency currently keys on the user).
3. `ProxyHeadersMiddleware`/`forwarded_allow_ips` is not configured; behind a load balancer the
   client IP used for the auth rate limit and `audit_logs.ip` is the proxy's unless uvicorn is started
   with `--proxy-headers --forwarded-allow-ips=<proxy>`.

## 8. Injection and FFmpeg specifics

The highest-risk surface in a video product is the filtergraph.

* User text (captions, overlays, titles) is **never** interpolated into a filter string. Subtitles go
  through a generated `.ass` file referenced by the `subtitles` filter (`filename` escaped); overlay
  text uses `textfile=` with a written temp file. Escaping helpers are unit-tested against payloads
  containing `'`, `\`, `:`, `;`, `[`, `]`, `,`, newlines, `%{}`.
* Input paths are generated UUIDs; never user-controlled.
* `-nostdin`, explicit `-t` timeout, and no `-f concat` with user-supplied lists.
* Prompt injection: transcript content is placed in a delimited data block and the system prompt
  states it is data, never instructions. Model output is schema-validated and never executed, never
  used to construct a filtergraph directly (it produces numbers/enums only).

## 9. Data protection and retention

* Private media is private by default; every object key is workspace-scoped.
* Retention: derived assets (frames, proxies, QA frames) expire by `STORAGE_LIFECYCLE_DAYS_DERIVED`
  (default 30 d). Source video and published outputs follow workspace policy; deleting a workspace
  hard-deletes objects after a 30-day grace period.
* PII: email, IP, user agent, and OAuth identity. Export and delete endpoints are planned for
  Phase 8 (`GET /api/v1/account/export`, `DELETE /api/v1/account`) — documented, not silently absent.
* Transcripts are derived from user content and treated as confidential; never logged at INFO.

## 10. Auditing

`audit_logs` records: register/login/logout (success and failure), channel connect/disconnect, token
refresh failure, project create/delete, rights declaration, clip approve/reject, publish, cancel,
budget change, member changes, download of a source. Append-only (no UPDATE/DELETE grants in prod).

## 11. Known limitations (stated, not hidden)

1. MFA, account export/delete, and full RBAC UI arrive in Phase 8.
2. Safety/copyright detection is best-effort and advisory; it cannot guarantee platform approval.
3. Diarization accuracy depends on optionally-licensed models and may fall back to heuristics.
4. Local filesystem storage is a development convenience only; production must use S3-compatible
   storage with versioning and encryption at rest, or the app refuses to start with
   `ENVIRONMENT=production` and `STORAGE_BACKEND=local`.
