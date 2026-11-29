/** The single place the browser talks to the API.
 *
 *  Every call goes through the Next.js rewrite at /api/v1/*, so the session cookie is first-party
 *  and there is no CORS configuration to get wrong. Mutating calls must carry the CSRF token; the
 *  token is held in memory and re-fetched from /auth/me after a reload, which is why `ensureCsrf`
 *  exists rather than stuffing it in localStorage.
 */

export class ApiError extends Error {
  status: number;
  code: string;
  detail: string;
  fields?: Record<string, string>;

  constructor(status: number, code: string, detail: string, fields?: Record<string, string>) {
    super(detail);
    this.name = "ApiError";
    this.status = status;
    this.code = code;
    this.detail = detail;
    this.fields = fields;
  }
}

/** The CSRF token lives in a readable cookie (`ac_csrf`) because the server keeps only a digest of
 *  it and therefore cannot hand it back on `/auth/me`. Reading the cookie directly is what makes a
 *  page reload survivable; the in-memory copy is just a fast path. */
const CSRF_COOKIE = "ac_csrf";

let csrfToken: string | null = null;

export function setCsrfToken(token: string | null): void {
  csrfToken = token;
}

export function getCsrfToken(): string | null {
  if (typeof document === "undefined") return csrfToken;
  const match = document.cookie
    .split("; ")
    .find((part) => part.startsWith(`${CSRF_COOKIE}=`));
  if (!match) return csrfToken;
  csrfToken = decodeURIComponent(match.slice(CSRF_COOKIE.length + 1));
  return csrfToken;
}

type RequestOptions = {
  method?: "GET" | "POST" | "PATCH" | "DELETE";
  body?: unknown;
  /** When set, the body is sent as multipart/form-data (file uploads). */
  form?: FormData;
  signal?: AbortSignal;
  /** Set to false for the recovery call itself, which must not recurse. */
  retryOnCsrfFailure?: boolean;
};

async function readError(response: Response): Promise<ApiError> {
  // The API returns RFC 9457 problem+json for errors. Falling back to a status line matters:
  // a proxy or crash can return HTML, and the UI must still show something truthful.
  let code = `http_${response.status}`;
  let detail = response.statusText || `request failed with ${response.status}`;
  let fields: Record<string, string> | undefined;
  try {
    const payload = await response.json();
    code = payload.code ?? payload.type ?? code;
    detail = payload.detail ?? payload.title ?? detail;
    if (Array.isArray(payload.fields)) {
      fields = Object.fromEntries(payload.fields.map((item: { path: string; message: string }) => [item.path, item.message]));
    } else if (Array.isArray(payload.errors)) {
      fields = {};
      for (const item of payload.errors) {
        const loc = Array.isArray(item.loc) ? item.loc.filter((p: unknown) => p !== "body") : [];
        if (loc.length) fields[String(loc[loc.length - 1])] = String(item.msg ?? "invalid");
      }
    }
  } catch {
    /* non-JSON error body; keep the status text */
  }
  return new ApiError(response.status, code, detail, fields);
}

/** Ask `/auth/me` to re-issue the readable CSRF cookie.
 *
 *  The server stores only a digest of the token, so it cannot return the one a page had. When the
 *  cookie is missing or stale the server rotates to a fresh token bound to the same session and
 *  publishes it as `ac_csrf`; reading that cookie is all this needs to do. Concurrent 403s share a
 *  single in-flight refresh so a burst of requests does not rotate the token repeatedly.
 */
let csrfRefresh: Promise<void> | null = null;

async function refreshCsrf(): Promise<void> {
  if (csrfRefresh) return csrfRefresh;
  csrfRefresh = (async () => {
    const response = await fetch("/api/v1/auth/me", {
      headers: { Accept: "application/json" },
      credentials: "same-origin",
      cache: "no-store",
    });
    if (!response.ok) {
      throw await readError(response);
    }
    setCsrfToken(null); // force the next read to come from the fresh cookie
  })().finally(() => {
    csrfRefresh = null;
  });
  return csrfRefresh;
}

export async function api<T>(path: string, options: RequestOptions = {}): Promise<T> {
  const { method = "GET", body, form, signal, retryOnCsrfFailure = true } = options;
  const send = async (): Promise<Response> => {
    const headers: Record<string, string> = { Accept: "application/json" };
    if (method !== "GET") {
      const token = getCsrfToken();
      if (token) headers["X-CSRF-Token"] = token;
    }
    let payload: BodyInit | undefined;
    if (form) {
      payload = form;
    } else if (body !== undefined) {
      headers["Content-Type"] = "application/json";
      payload = JSON.stringify(body);
    }
    return fetch(path, {
      method,
      headers,
      body: payload,
      credentials: "same-origin",
      signal,
    });
  };

  let response = await send();

  // A 403 on a mutating call is, in practice, a stale or missing CSRF token rather than a real
  // authorisation problem — the session itself was accepted. Refresh the token once and retry.
  // This is what makes a reloaded tab (or a browser that dropped the cookie) usable again instead
  // of leaving every action failing with a bare "forbidden".
  if (
    response.status === 403 &&
    method !== "GET" &&
    retryOnCsrfFailure &&
    !path.startsWith("/api/v1/auth/")
  ) {
    try {
      await refreshCsrf();
    } catch {
      /* fall through and report the original 403 */
    }
    response = await send();
  }

  if (!response.ok) throw await readError(response);
  if (response.status === 204) return undefined as T;
  const text = await response.text();
  return (text ? JSON.parse(text) : undefined) as T;
}
