// @vitest-environment node
/**
 * Tests for the `/api/v1/*` proxy route.
 *
 * Run in the node environment because the route is server code: it uses `fetch`, `Headers` and
 * streams, and the browser globals jsdom provides would mask exactly the behaviour under test.
 *
 * `fetch` is stubbed rather than a real server being started: what matters here is how the route
 * *translates* a request and an upstream response, and each case below is a translation bug that
 * has a real consequence (collapsed cookies break sign-in, a followed redirect downloads a video
 * into the function, a swallowed error yields the "could not verify your session" dead end).
 */

import { afterEach, beforeEach, describe, expect, it, vi } from "vitest";

import { GET, POST } from "../app/api/v1/[...path]/route";

const ORIGINAL_TARGET = process.env.API_INTERNAL_URL;

function call(
  path: string[],
  init: RequestInit & { url?: string } = {},
) {
  const request = new Request(init.url ?? `https://app.test/api/v1/${path.join("/")}`, init);
  return GET(request, { params: Promise.resolve({ path }) });
}

function post(path: string[], init: RequestInit & { url?: string } = {}) {
  const request = new Request(init.url ?? `https://app.test/api/v1/${path.join("/")}`, init);
  return POST(request, { params: Promise.resolve({ path }) });
}

let calls: { url: string; init: RequestInit }[] = [];

beforeEach(() => {
  calls = [];
  process.env.API_INTERNAL_URL = "https://api.test";
});

afterEach(() => {
  vi.unstubAllGlobals();
  if (ORIGINAL_TARGET === undefined) delete process.env.API_INTERNAL_URL;
  else process.env.API_INTERNAL_URL = ORIGINAL_TARGET;
});

describe("proxy target resolution", () => {
  it("reads API_INTERNAL_URL at request time, not build time", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push({ url, init });
        return new Response("{}", { status: 200, headers: { "content-type": "application/json" } });
      }),
    );

    await call(["auth", "me"]);

    expect(calls).toHaveLength(1);
    expect(calls[0].url).toBe("https://api.test/api/v1/auth/me");
  });

  it("honours a target set only after import (the Vercel build/runtime split)", async () => {
    // This is the regression: with a rewrite, the destination was frozen at build time.
    process.env.API_INTERNAL_URL = "https://changed-at-runtime.test";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push({ url, init: {} });
        return new Response("{}", { status: 200 });
      }),
    );

    await call(["auth", "me"]);

    expect(calls[0].url).toContain("changed-at-runtime.test");
  });

  it("strips a trailing slash from the target so the path is not doubled", async () => {
    process.env.API_INTERNAL_URL = "https://api.test/";
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push({ url, init: {} });
        return new Response("{}", { status: 200 });
      }),
    );

    await call(["auth", "me"]);

    expect(calls[0].url).toBe("https://api.test/api/v1/auth/me");
    expect(calls[0].url).not.toContain("//api/v1");
  });

  it("preserves the query string", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string) => {
        calls.push({ url, init: {} });
        return new Response("{}", { status: 200 });
      }),
    );

    await call(["workspaces", "abc", "projects"], {
      url: "https://app.test/api/v1/workspaces/abc/projects?limit=20&offset=40",
    });

    expect(calls[0].url).toBe("https://api.test/api/v1/workspaces/abc/projects?limit=20&offset=40");
  });
});

describe("response handling", () => {
  it("forwards every Set-Cookie separately", async () => {
    // Sign-in sets ac_session AND ac_csrf. Joined into one header, the browser keeps only the
    // first and then every mutating request fails CSRF.
    const upstream = new Response("{}", { status: 200 });
    upstream.headers.append("set-cookie", "ac_session=abc; HttpOnly; Path=/");
    upstream.headers.append("set-cookie", "ac_csrf=xyz; Path=/");

    vi.stubGlobal("fetch", vi.fn(async () => upstream));

    const response = await call(["auth", "login"]);
    const cookies = response.headers.getSetCookie();

    expect(cookies).toHaveLength(2);
    expect(cookies[0]).toContain("ac_session=abc");
    expect(cookies[1]).toContain("ac_csrf=xyz");
  });

  it("passes a 307 through instead of following it", async () => {
    // The media endpoint answers 307 to a signed S3 URL. Following it would pull the whole video
    // through the function and re-emit it.
    const upstream = new Response(null, {
      status: 307,
      headers: { location: "https://bucket.example/clip.mp4?sig=abc" },
    });
    const fetchMock = vi.fn(async (_url: string, init: RequestInit) => {
      expect(init.redirect).toBe("manual");
      return upstream;
    });
    vi.stubGlobal("fetch", fetchMock);

    const response = await call(["workspaces", "w", "clips", "c", "media"]);

    expect(response.status).toBe(307);
    expect(response.headers.get("location")).toBe("https://bucket.example/clip.mp4?sig=abc");
  });

  it("preserves the upstream status and problem+json body", async () => {
    const body = JSON.stringify({
      type: "https://docs.autoclip.ai/errors/invalid_credentials",
      title: "Invalid credentials",
      status: 401,
      code: "invalid_credentials",
      detail: "email or password is incorrect",
    });
    vi.stubGlobal(
      "fetch",
      vi.fn(
        async () =>
          new Response(body, {
            status: 401,
            headers: { "content-type": "application/problem+json" },
          }),
      ),
    );

    const response = await call(["auth", "login"]);
    expect(response.status).toBe(401);
    expect(response.headers.get("content-type")).toContain("problem+json");
    expect(await response.json()).toMatchObject({ code: "invalid_credentials" });
  });

  it("does not attach a body to a 204", async () => {
    vi.stubGlobal("fetch", vi.fn(async () => new Response(null, { status: 204 })));
    const response = await call(["auth", "logout"], { method: "POST" });
    expect(response.status).toBe(204);
    expect(response.body).toBeNull();
  });

  it("never caches a proxied response", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => new Response("{}", { status: 200, headers: { "cache-control": "public, max-age=60" } })),
    );
    const response = await call(["auth", "me"]);
    expect(response.headers.get("cache-control")).toBe("no-store");
  });
});

describe("request forwarding", () => {
  it("does not forward hop-by-hop or host headers", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push({ url, init });
        return new Response("{}", { status: 200 });
      }),
    );

    await call(["auth", "me"], {
      headers: { origin: "https://app.test", "x-custom": "keep-me" },
    });

    const sent = new Headers(calls[0].init.headers);
    expect(sent.get("host")).toBeNull();
    expect(sent.get("connection")).toBeNull();
    // Everything else survives: the backend needs Origin (CSRF) and any custom header.
    expect(sent.get("origin")).toBe("https://app.test");
    expect(sent.get("x-custom")).toBe("keep-me");
  });

  it("forwards request bodies on POST", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async (url: string, init: RequestInit) => {
        calls.push({ url, init });
        return new Response("{}", { status: 200 });
      }),
    );

    await post(["auth", "auth0", "exchange"], {
      method: "POST",
      headers: { "content-type": "application/json" },
      body: JSON.stringify({ access_token: "token-value" }),
    });

    expect(calls[0].init.method).toBe("POST");
    expect(calls[0].init.body).toBeDefined();
  });
});

describe("failure reporting", () => {
  it("answers 502 with an actionable code when the API is unreachable", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );

    const response = await call(["auth", "me"]);
    expect(response.status).toBe(502);
    const body = await response.json();
    expect(body.code).toBe("upstream_unreachable");
  });

  it("names API_INTERNAL_URL in the hint when the target is loopback", async () => {
    // The exact production failure: a build machine's default target, reached at runtime.
    process.env.API_INTERNAL_URL = "http://127.0.0.1:8000";
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );

    const body = await (await call(["auth", "me"])).json();

    expect(body.detail).toContain("API_INTERNAL_URL");
    expect(body.detail).not.toContain("https://");
  });

  it("does not leak the target host when it is not loopback", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        throw new TypeError("fetch failed");
      }),
    );

    const body = await (await call(["auth", "me"])).json();

    // A browser-facing error must not become a map of the internal network.
    expect(JSON.stringify(body)).not.toContain("api.test");
  });

  it("answers 504 when the upstream times out", async () => {
    vi.stubGlobal(
      "fetch",
      vi.fn(async () => {
        const error = new Error("aborted");
        error.name = "AbortError";
        throw error;
      }),
    );

    const response = await call(["auth", "me"]);
    expect(response.status).toBe(504);
    expect((await response.json()).code).toBe("upstream_timeout");
  });
});
