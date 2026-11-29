/**
 * Authorization Code Flow with PKCE, plus OIDC state/nonce handling.
 *
 * Why PKCE and not an implicit flow: the SPA is a public client — anything it holds is visible to
 * its user. PKCE replaces the client secret with a one-time proof that the code being redeemed was
 * requested by the same browser, so an intercepted authorization code is worthless on its own.
 * There is no client secret anywhere in this file, and there cannot be: the browser cannot keep one.
 *
 * What is stored, and for how long:
 *
 *   sessionStorage  code_verifier, state, nonce, and the post-login path.
 *
 * `sessionStorage` and not `localStorage`, because these values are single-use and must die with
 * the browser tab — a verifier left lying around in `localStorage` outlives the flow it belongs to.
 * They are removed the moment the callback consumes them, whether or not it succeeds.
 *
 * The access token is never written to storage at all. It is handed to the API once
 * (`/auth/auth0/exchange`), which replies with the same HttpOnly session cookie the local login
 * uses. Nothing readable by script becomes a credential, and `localStorage` is never touched.
 */

import { randomString } from "./pkce";

export type Auth0Config = {
  enabled: boolean;
  domain: string | null;
  client_id: string | null;
  audience: string | null;
  issuer: string | null;
  callback_url: string | null;
  logout_url: string | null;
  allow_local: boolean;
};

export type TokenResponse = {
  access_token: string;
  id_token?: string;
  expires_in: number;
  token_type: string;
  scope?: string;
};

type FlowState = {
  verifier: string;
  state: string;
  nonce: string;
  returnTo: string;
  createdAt: number;
};

const FLOW_KEY = "autoclip.auth0.flow";

/** A flow older than this is abandoned: an overnight tab must not complete a stale authorisation. */
const FLOW_TTL_MS = 10 * 60 * 1000;

function base64Url(bytes: Uint8Array): string {
  let binary = "";
  for (const byte of bytes) binary += String.fromCharCode(byte);
  return btoa(binary).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");
}

/** S256 challenge: `BASE64URL(SHA256(ASCII(verifier)))`, per RFC 7636 §4.2. */
export async function codeChallenge(verifier: string): Promise<string> {
  const digest = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(verifier));
  return base64Url(new Uint8Array(digest));
}

export function buildAuthorizeUrl(
  config: Auth0Config,
  params: { challenge: string; state: string; nonce: string },
): string {
  if (!config.domain || !config.client_id) {
    throw new Error("Auth0 is not configured on this deployment");
  }
  const url = new URL("/authorize", config.domain);
  url.searchParams.set("response_type", "code");
  url.searchParams.set("client_id", config.client_id);
  url.searchParams.set("redirect_uri", config.callback_url || `${window.location.origin}/callback`);
  url.searchParams.set("scope", "openid profile email offline_access");
  url.searchParams.set("code_challenge", params.challenge);
  url.searchParams.set("code_challenge_method", "S256");
  url.searchParams.set("state", params.state);
  url.searchParams.set("nonce", params.nonce);
  if (config.audience) url.searchParams.set("audience", config.audience);
  return url.toString();
}

/** Start the redirect. Returns the URL instead of navigating when `dryRun` is set (used by tests). */
export async function beginLogin(config: Auth0Config, returnTo: string, dryRun = false) {
  const verifier = randomString(64);
  const state = randomString(32);
  const nonce = randomString(32);
  const flow: FlowState = {
    verifier,
    state,
    nonce,
    returnTo,
    createdAt: Date.now(),
  };
  const url = buildAuthorizeUrl(config, {
    challenge: await codeChallenge(verifier),
    state,
    nonce,
  });
  if (!dryRun) {
    // Stored *before* navigating: a redirect can complete before an async write would have.
    sessionStorage.setItem(FLOW_KEY, JSON.stringify(flow));
    window.location.assign(url);
  }
  return { url, flow };
}

export type CallbackResult =
  | { ok: true; code: string; verifier: string; returnTo: string }
  | { ok: false; error: string; errorDescription: string | null };

/** Read and clear the pending flow. Always clears: a replayed callback must not succeed twice. */
export function takeFlow(): FlowState | null {
  const raw = sessionStorage.getItem(FLOW_KEY);
  sessionStorage.removeItem(FLOW_KEY);
  if (!raw) return null;
  try {
    const flow = JSON.parse(raw) as FlowState;
    if (!flow.verifier || !flow.state) return null;
    if (Date.now() - flow.createdAt > FLOW_TTL_MS) return null;
    return flow;
  } catch {
    return null;
  }
}

/**
 * Validate the provider's response to the authorization request.
 *
 * `state` is compared *before* anything else is believed: an unsolicited callback — one a malicious
 * site could trigger by navigating this tab to `/callback?...` — is rejected here, not by a
 * downstream API error. The error branch is handled first because Auth0 reports failures
 * (`access_denied`, `login_required`) via `error`/`error_description` with no code.
 */
export function parseCallback(search: string, expectedState: string | null): CallbackResult {
  const params = new URLSearchParams(search);
  const error = params.get("error");
  if (error) {
    return {
      ok: false,
      error,
      errorDescription: params.get("error_description"),
    };
  }
  const state = params.get("state");
  const code = params.get("code");
  if (!state || !expectedState || state !== expectedState) {
    return { ok: false, error: "state_mismatch", errorDescription: null };
  }
  if (!code) {
    return { ok: false, error: "missing_code", errorDescription: null };
  }
  return { ok: true, code, verifier: "", returnTo: "/dashboard" };
}

export async function exchangeCode(
  config: Auth0Config,
  code: string,
  verifier: string,
): Promise<TokenResponse> {
  if (!config.domain || !config.client_id) {
    throw new Error("Auth0 is not configured on this deployment");
  }
  const response = await fetch(`https://${stripScheme(config.domain)}/oauth/token`, {
    method: "POST",
    headers: { "Content-Type": "application/json" },
    body: JSON.stringify({
      grant_type: "authorization_code",
      client_id: config.client_id,
      code,
      code_verifier: verifier,
      redirect_uri: config.callback_url || `${window.location.origin}/callback`,
    }),
  });
  if (!response.ok) {
    // The provider's message is shown, but the response body is not: it can echo the code.
    throw new Error(`the identity provider rejected the sign-in (${response.status})`);
  }
  return (await response.json()) as TokenResponse;
}

export function stripScheme(domain: string): string {
  return domain.replace(/^https?:\/\//, "").replace(/\/$/, "");
}

/** Where to send the browser to end the provider session too, not just the local one. */
export function buildLogoutUrl(config: Auth0Config): string | null {
  if (!config.domain || !config.client_id) return null;
  const url = new URL("/v2/logout", config.domain);
  url.searchParams.set("client_id", config.client_id);
  url.searchParams.set(
    "returnTo",
    config.logout_url || (typeof window !== "undefined" ? window.location.origin : ""),
  );
  return url.toString();
}
