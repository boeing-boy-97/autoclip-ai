/**
 * Cryptographic randomness, with one implementation so browser and tests agree.
 *
 * `crypto.randomUUID` and `crypto.getRandomValues` are both available in every browser this app
 * supports and in Node 18+, so there is no fallback to `Math.random` — a predictable PKCE verifier
 * is not a weaker verifier, it is no protection at all, and silently degrading to one would be
 * worse than failing.
 */

const ALPHABET = "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789-._~";

/** A URL-safe random string of `length` characters, uniformly distributed over the RFC 3986 set. */
export function randomString(length: number): string {
  const bytes = new Uint8Array(length);
  crypto.getRandomValues(bytes);
  let out = "";
  for (const byte of bytes) {
    // 64 characters, so the modulo is unbiased for byte values 0..255 (4 × 64 = 256).
    out += ALPHABET[byte % ALPHABET.length];
  }
  return out;
}

/** RFC 7636 §4.1: the verifier is 43–128 characters from the unreserved set. */
export function isValidVerifier(verifier: string): boolean {
  return /^[A-Za-z0-9\-._~]{43,128}$/.test(verifier);
}
