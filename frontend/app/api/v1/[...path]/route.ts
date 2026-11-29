/**
 * Server-side proxy for `/api/v1/*` → the FastAPI backend.
 *
 * Why this exists as a Route Handler rather than the `rewrites()` entry that used to be in
 * `next.config.mjs`:
 *
 * A rewrite is resolved when `next build` runs and the destination is baked into
 * `.next/routes-manifest.json`. On a host like Vercel the build happens in a clean container with
 * no `API_INTERNAL_URL`, so the destination fell back to `http://127.0.0.1:8000` — the build
 * machine's own loopback, not the backend. Every proxied request then failed, the browser got a
 * non-JSON error, and the UI surfaced "Could not verify your session" with no way forward.
 *
 * This handler resolves the target per request instead, so the value only has to exist in the
 * *runtime* environment. There is now exactly one mechanism for this in the repository (the
 * rewrite was removed), which is also why it is testable.
 *
 * Three things here are easy to get wrong and are deliberate:
 *
 * 1. **Every `Set-Cookie` is forwarded separately.** Login sets both `ac_session` and `ac_csrf`.
 *    `Headers.set()` would collapse them into one comma-joined value and silently break sign-in,
 *    so the headers are rebuilt with `append()`.
 * 2. **Redirects are not followed.** `GET .../clips/{id}/media` answers `307` with a signed S3 URL
 *    when object storage is in use. `fetch` follows redirects by default, which would download the
 *    video into the function and then re-emit it — broken and expensive. `redirect: "manual"`
 *    passes the 307 through so the browser fetches the object directly.
 * 3. **Bodies are streamed, not buffered.** Uploads arrive as `ReadableStream`; buffering would
 *    hold an entire video in memory per request.
 */

export const runtime = "nodejs";
// Proxied responses are per-session and must never be cached or prerendered.
export const dynamic = "force-dynamic";

/** Vercel caps a serverless request body at ~4.5 MB; streams still work behind a normal server. */
const PROXY_TIMEOUT_MS = Number(process.env.API_PROXY_TIMEOUT_MS ?? 600_000);

/** Headers that describe this hop and must not be forwarded to the next one. */
const HOP_BY_HOP = new Set([
  "connection",
  "keep-alive",
  "proxy-authenticate",
  "proxy-authorization",
  "te",
  "trailer",
  "transfer-encoding",
  "upgrade",
  "host",
  "accept-encoding",
  // Set by `fetch` itself; forwarding a stale value breaks the request.
  "content-length",
]);

function targetBase(): string {
  const raw = process.env.API_INTERNAL_URL?.trim();
  if (raw) return raw.replace(/\/+$/, "");
  // Only correct for a same-machine deployment. A remote host must set API_INTERNAL_URL; the
  // failure below says so rather than letting every call fail with an opaque network error.
  return "http://127.0.0.1:8000";
}

function isLoopback(url: string): boolean {
  try {
    const { hostname } = new URL(url);
    return hostname === "127.0.0.1" || hostname === "localhost" || hostname === "::1";
  } catch {
    return false;
  }
}

/** RFC 9457 problem+json, matching what the API itself returns so `readError` parses it. */
function problem(status: number, code: string, detail: string): Response {
  return new Response(
    JSON.stringify({
      type: `https://docs.autoclip.ai/errors/${code}`,
      title: code.replace(/_/g, " "),
      status,
      code,
      detail,
    }),
    {
      status,
      headers: { "content-type": "application/problem+json", "cache-control": "no-store" },
    },
  );
}

async function proxy(request: Request, context: { params: Promise<{ path: string[] }> }) {
  const { path } = await context.params;
  const base = targetBase();
  const incoming = new URL(request.url);
  const url = `${base}/api/v1/${path.join("/")}${incoming.search}`;

  const headers = new Headers();
  request.headers.forEach((value, key) => {
    if (!HOP_BY_HOP.has(key.toLowerCase())) headers.set(key, value);
  });
  // Let the backend see the real client, so its per-IP throttles key on something meaningful.
  const forwardedFor = request.headers.get("x-forwarded-for");
  if (forwardedFor) headers.set("x-forwarded-for", forwardedFor);

  const hasBody = !["GET", "HEAD"].includes(request.method);

  const controller = new AbortController();
  const timer = setTimeout(() => controller.abort(), PROXY_TIMEOUT_MS);

  let upstream: Response;
  try {
    upstream = await fetch(url, {
      method: request.method,
      headers,
      body: hasBody ? request.body : undefined,
      // Required by Node's fetch when sending a streamed body.
      ...(hasBody ? { duplex: "half" } : {}),
      redirect: "manual",
      signal: controller.signal,
      cache: "no-store",
    } as RequestInit);
  } catch (error) {
    const aborted = error instanceof Error && error.name === "AbortError";
    if (aborted) {
      return problem(504, "upstream_timeout", "the API did not answer in time; try again");
    }
    // The message names the variable, not the host: this text reaches a browser.
    const hint = isLoopback(base)
      ? " The API is not reachable at its configured address. Set API_INTERNAL_URL on this " +
        "deployment to the backend's URL."
      : "";
    return problem(
      502,
      "upstream_unreachable",
      `the API could not be reached.${hint}`,
    );
  } finally {
    clearTimeout(timer);
  }

  // Rebuild the header list rather than copying the object, so repeated headers survive.
  const responseHeaders = new Headers();
  const setCookies = upstream.headers.getSetCookie?.() ?? [];
  upstream.headers.forEach((value, key) => {
    const lower = key.toLowerCase();
    if (lower === "set-cookie" || HOP_BY_HOP.has(lower)) return;
    responseHeaders.set(key, value);
  });
  for (const cookie of setCookies) responseHeaders.append("set-cookie", cookie);
  responseHeaders.set("cache-control", "no-store");

  // 204/304 must not carry a body.
  if (upstream.status === 204 || upstream.status === 304) {
    return new Response(null, { status: upstream.status, headers: responseHeaders });
  }

  return new Response(upstream.body, {
    status: upstream.status,
    headers: responseHeaders,
  });
}

export const GET = proxy;
export const POST = proxy;
export const PUT = proxy;
export const PATCH = proxy;
export const DELETE = proxy;
export const HEAD = proxy;
export const OPTIONS = proxy;
