import { describe, expect, it, beforeEach } from "vitest";

import {
  buildAuthorizeUrl,
  buildLogoutUrl,
  codeChallenge,
  parseCallback,
  stripScheme,
  type Auth0Config,
} from "../lib/auth0";
import { isValidVerifier, randomString } from "../lib/pkce";

const config: Auth0Config = {
  enabled: true,
  domain: "https://tenant.test",
  client_id: "spa-client-id",
  audience: "https://api.autoclip.test",
  issuer: "https://tenant.test",
  callback_url: "http://localhost:3000/callback",
  logout_url: "http://localhost:3000/",
  allow_local: false,
};

describe("PKCE primitives", () => {
  it("generates verifiers inside the RFC 7636 length and character bounds", () => {
    const verifier = randomString(64);
    expect(verifier).toHaveLength(64);
    expect(isValidVerifier(verifier)).toBe(true);
  });

  it("generates a different verifier every time", () => {
    const values = new Set(Array.from({ length: 20 }, () => randomString(64)));
    expect(values.size).toBe(20);
  });

  it("rejects a verifier that is too short to be one", () => {
    expect(isValidVerifier("short")).toBe(false);
  });

  it("produces the documented S256 challenge for a known verifier", async () => {
    // RFC 7636 Appendix B: the canonical example, so a regression in the encoding is obvious.
    const challenge = await codeChallenge("dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk");
    expect(challenge).toBe("E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM");
  });

  it("emits base64url, never standard base64", async () => {
    const challenge = await codeChallenge(randomString(64));
    expect(challenge).not.toMatch(/[+/=]/);
  });
});

describe("authorization URL", () => {
  it("uses the authorization code flow with an S256 challenge and state", () => {
    const url = new URL(
      buildAuthorizeUrl(config, { challenge: "abc", state: "state-1", nonce: "nonce-1" }),
    );
    expect(url.origin).toBe("https://tenant.test");
    expect(url.pathname).toBe("/authorize");
    expect(url.searchParams.get("response_type")).toBe("code");
    expect(url.searchParams.get("code_challenge_method")).toBe("S256");
    expect(url.searchParams.get("code_challenge")).toBe("abc");
    expect(url.searchParams.get("state")).toBe("state-1");
    expect(url.searchParams.get("nonce")).toBe("nonce-1");
    expect(url.searchParams.get("client_id")).toBe("spa-client-id");
    expect(url.searchParams.get("audience")).toBe("https://api.autoclip.test");
  });

  it("never sends a client secret, because a public client has none", () => {
    const url = buildAuthorizeUrl(config, { challenge: "a", state: "s", nonce: "n" });
    expect(url.toLowerCase()).not.toContain("secret");
  });

  it("requests the scopes the app actually uses", () => {
    const url = new URL(buildAuthorizeUrl(config, { challenge: "a", state: "s", nonce: "n" }));
    const scope = url.searchParams.get("scope") ?? "";
    for (const required of ["openid", "profile", "email"]) {
      expect(scope.split(" ")).toContain(required);
    }
  });

  it("refuses to build a URL when the deployment has no tenant", () => {
    expect(() =>
      buildAuthorizeUrl(
        { ...config, domain: null, client_id: null },
        { challenge: "a", state: "s", nonce: "n" },
      ),
    ).toThrow(/not configured/i);
  });

  it("omits the audience when none is configured rather than sending an empty one", () => {
    const url = new URL(
      buildAuthorizeUrl(
        { ...config, audience: null },
        { challenge: "a", state: "s", nonce: "n" },
      ),
    );
    expect(url.searchParams.has("audience")).toBe(false);
  });
});

describe("callback parsing", () => {
  it("accepts a matching state and code", () => {
    const result = parseCallback("?code=abc123&state=expected", "expected");
    expect(result.ok).toBe(true);
    if (result.ok) expect(result.code).toBe("abc123");
  });

  it("rejects a mismatched state — the CSRF case", () => {
    const result = parseCallback("?code=abc123&state=attacker", "expected");
    expect(result).toMatchObject({ ok: false, error: "state_mismatch" });
  });

  it("rejects when the tab holds no pending flow at all", () => {
    const result = parseCallback("?code=abc123&state=anything", null);
    expect(result).toMatchObject({ ok: false, error: "state_mismatch" });
  });

  it("rejects a callback with a state but no code", () => {
    const result = parseCallback("?state=expected", "expected");
    expect(result).toMatchObject({ ok: false, error: "missing_code" });
  });

  it("surfaces the provider's error instead of a mystery failure", () => {
    const result = parseCallback(
      "?error=access_denied&error_description=User+cancelled",
      "expected",
    );
    expect(result).toMatchObject({
      ok: false,
      error: "access_denied",
      errorDescription: "User cancelled",
    });
  });

  it("prefers the provider's error over a present code", () => {
    const result = parseCallback("?error=login_required&code=abc&state=expected", "expected");
    expect(result).toMatchObject({ ok: false, error: "login_required" });
  });
});

describe("logout URL", () => {
  it("ends the provider session and returns to the configured page", () => {
    const url = new URL(buildLogoutUrl(config) as string);
    expect(url.pathname).toBe("/v2/logout");
    expect(url.searchParams.get("client_id")).toBe("spa-client-id");
    expect(url.searchParams.get("returnTo")).toBe("http://localhost:3000/");
  });

  it("returns null when the provider is not configured", () => {
    expect(buildLogoutUrl({ ...config, domain: null })).toBeNull();
  });
});

describe("domain normalisation", () => {
  beforeEach(() => {
    // no-op: stripScheme is pure, this documents that these cases share no state
  });

  it("strips scheme and trailing slash, since the token endpoint is built from it", () => {
    expect(stripScheme("https://tenant.test/")).toBe("tenant.test");
    expect(stripScheme("http://tenant.test")).toBe("tenant.test");
    expect(stripScheme("tenant.test")).toBe("tenant.test");
  });
});
