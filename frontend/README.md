# AutoClipper web — frontend

Next.js 15 (App Router), React 19, TypeScript strict, no UI framework. The stylesheet is a small
hand-written design system in [`app/globals.css`](app/globals.css).

For the system as a whole see the [root README](../README.md); for deployment see
[`docs/DEPLOY.md`](../docs/DEPLOY.md) §7.

---

## Run it

```bash
npm ci
API_INTERNAL_URL=http://127.0.0.1:8000 npm run dev        # development
```

Production, locally:

```bash
API_INTERNAL_URL=http://127.0.0.1:8000 npm run build
API_INTERNAL_URL=http://127.0.0.1:8000 npm start
```

Quality gates:

```bash
npm run lint        # eslint, zero warnings tolerated
npm run typecheck   # tsc --noEmit
npm test            # vitest
npm run build
```

Requires Node 22.12+ (or 20.19+). `tsc` is a local devDependency — running `npx tsc` before
`npm ci` installs an unrelated package named `tsc` from the registry instead of type-checking.

---

## How the browser talks to the API

The browser only ever calls **same-origin `/api/v1/*`**. A Route Handler,
[`app/api/v1/[...path]/route.ts`](app/api/v1/[...path]/route.ts), forwards each request to
`API_INTERNAL_URL`. Consequences, all intentional:

* The session cookie is **first-party**, so there is no CORS configuration to get wrong.
* `API_INTERNAL_URL` is server-side only. The browser never learns the API's address.
* It is read **per request**, so it can be changed on a running deployment without a rebuild.

> **Do not reintroduce a `rewrites()` entry for `/api/v1`.** A rewrite's destination is resolved at
> `next build` and frozen into `.next/routes-manifest.json`. A host that builds without
> `API_INTERNAL_URL` then ships a proxy pointing at the *build machine's* loopback, and every API
> call fails at runtime with no server-side error to find. That bug shipped once; the handler's
> docstring records it. There must be exactly one mechanism.

Three details in the handler are load-bearing:

| Detail | What breaks without it |
|---|---|
| Every `Set-Cookie` forwarded separately | `Headers.set` collapses `ac_session` + `ac_csrf` into one value — sign-in appears to work, then every save fails CSRF |
| `redirect: "manual"` | Media answers `307` to a signed URL; `fetch` follows it by default and pulls the whole video through the function |
| Streaming the body | Buffering holds an entire upload in memory per request |

When the API cannot be reached the handler answers `502 upstream_unreachable` (naming
`API_INTERNAL_URL` if the target is the loopback fallback) or `504 upstream_timeout`, as
`application/problem+json` the client already parses.

### Where the target comes from

| Where the frontend runs | `API_INTERNAL_URL` |
|---|---|
| local dev | `http://localhost:8000` |
| docker compose | `http://api:8000` |
| Vercel + Render API | the API's public URL, no trailing slash |

---

## The two things to know

**1. The CSRF token comes from a cookie, not a response body.** The API stores only a digest of the
token, so it cannot hand the token back on `/auth/me`. It publishes it as `ac_csrf`, readable by
design so a reloaded page can still mutate, and never trusted alone — it is only compared against the
`X-CSRF-Token` header and the stored digest. `getCsrfToken()` in [`lib/api.ts`](lib/api.ts) reads it;
`api()` retries once through `/auth/me` when a mutation answers `403`, which is what makes a reloaded
tab usable instead of "forbidden" forever.

**2. A 5xx is not a logout.** `SessionProvider` sends only `401` to the anonymous state. A `502`, a
`503` from a missing database, and a `500` from a bug all become the outage state with the API's own
`code` and `detail` quoted — a user must never be shown a sign-in form that cannot succeed and be
told their password is wrong.

---

## Screens

| Route | Purpose |
|---|---|
| `/` | Landing. Signed out: what the product does. Signed in: greeting + dashboard link. Outage: the panel. Never redirects. |
| `/login`, `/register` | Credential forms; Auth0 button when configured |
| `/callback` | Auth0 redirect target — exchanges the code, then redirects |
| `/dashboard` | Workspace counts, recent projects and activity |
| `/projects` | List, create, paginate |
| `/projects/[projectId]` | Stages, transcript, moments, clips, upload, analyse, generate |
| `/jobs` | Queue view with cancel and retry |
| `/clips/[clipId]` | Preview, captions, render, download, versions |

Routing guards live in [`components/Shell.tsx`](components/Shell.tsx) rather than in each page, so a
new screen cannot forget to check the session. `app/error.tsx` is a route-level boundary — one bad
field in one card should not replace the whole app with Next's generic exception page.

---

## Layout

```
app/
  layout.tsx      metadata, viewport, SessionProvider + Shell
  globals.css     the design system
  page.tsx        landing / outage
  api/v1/[...path]/route.ts   the API proxy
  */page.tsx      screens
components/
  Shell.tsx       sidebar, nav, session gate, workspace switcher
  Outage.tsx      the shared failure panel
  ClipCard.tsx    clip preview / actions
  ui.tsx          badges, banners, skeletons, score bars, progress
lib/
  api.ts          the single fetch wrapper + problem+json parsing + CSRF retry
  session.tsx     session context: who am I, which workspace, login/logout
  auth0.ts        PKCE begin/exchange, logout URL
  pkce.ts         verifier + challenge
  types.ts        wire types
  format.ts       durations, relative times, state labels
  preference.ts   workspace selection persistence
```

`lib/types.ts` is deliberately hand-written rather than generated. Two crashes came from guessing a
response shape; when a type is added it should be copied from a real response body first.

---

## Accessibility and layout

`data-active` on nav links, `aria-current="page"` for the current one, `role="alert"` on error
banners, `:focus-visible` outlines throughout, and a `prefers-reduced-motion` block that disables
spinners and transitions. The sidebar collapses to a horizontal bar at 900px and the main column
pads down at 600px; `viewport` is exported so phones do not render at 980px.

---

## Testing

```bash
npm test
```

61 tests across 8 files:

| File | Covers |
|---|---|
| `proxy.test.ts` | Route Handler: runtime target, multi-`Set-Cookie`, 307 passthrough, hop-by-hop stripping, 502/504, no host leak (15 tests) |
| `session.test.tsx` | Session lifecycle, blocked localStorage, outage vs logout, stale-refresh ordering |
| `api.test.ts` | problem+json parsing, CSRF retry |
| `auth0.test.ts` | PKCE, state validation, logout URL |
| `root-page.test.tsx` | **the hang regression**, landing/outage/signed-in, login under outage |
| `projects.test.tsx`, `clip.test.tsx` | Screen rendering against mocked responses |
| `format.test.ts` | Duration and relative-time formatting |

`fetch` is stubbed rather than the module under test, so the tests exercise the real request path.
There is no browser in CI; screens are verified through Testing Library against the real DOM the
app renders.

---

## Known limitations

* Video uploads through a Vercel-hosted function hit that platform's ~4.5 MB body cap. Real uploads
  need a container-hosted frontend or a direct-to-S3 path. Streaming means memory is not the limit —
  the platform cap is.
* The clip preview is a `<video>` element; there is no timeline scrubbing or caption editor yet.
* No dark/light theme switch. The app is dark by design.
