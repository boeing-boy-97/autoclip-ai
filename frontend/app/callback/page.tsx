"use client";

/**
 * The Auth0 redirect target.
 *
 * This page owns one job: turn `?code=…&state=…` into an application session, then leave. It is a
 * route of its own rather than the login page because a callback is not a form — it always
 * navigates somewhere afterwards, and mixing the two made the login page flash its inputs for a
 * frame during an OAuth round trip.
 *
 * Nothing is trusted from the URL. `state` is compared against the value this tab stored before
 * redirecting; the code is worthless without the PKCE verifier held in sessionStorage; and the
 * resulting access token never touches storage — it is posted once to `/auth/auth0/exchange` and
 * traded for the ordinary HttpOnly session cookie.
 */

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useRef, useState } from "react";

import { ApiError } from "@/lib/api";
import { exchangeCode, parseCallback, takeFlow } from "@/lib/auth0";
import { useSession } from "@/lib/session";

export default function CallbackPage() {
  const { auth0, completeAuth0Login, status } = useSession();
  const router = useRouter();
  const [error, setError] = useState<string | null>(null);
  // React 18 dev mode runs effects twice; the authorization code is single-use, so a second
  // exchange must be prevented rather than allowed to overwrite a good session with a 4xx.
  const started = useRef(false);

  useEffect(() => {
    if (started.current || !auth0) return;
    if (!auth0.enabled) {
      setError("This deployment is not configured for sign-in. Use the form instead.");
      return;
    }
    started.current = true;

    const flow = takeFlow();
    const result = parseCallback(window.location.search, flow?.state ?? null);
    if (!result.ok) {
      // `access_denied` is the ordinary "user pressed cancel" case; everything else is a fault.
      setError(
        result.error === "access_denied"
          ? "Sign-in was cancelled."
          : result.errorDescription || "Sign-in could not be completed. Please try again.",
      );
      return;
    }
    if (!flow) {
      setError("This sign-in link has expired or was already used. Please sign in again.");
      return;
    }

    void (async () => {
      try {
        const tokens = await exchangeCode(auth0, result.code, flow.verifier);
        await completeAuth0Login(tokens.access_token, flow.returnTo || "/dashboard");
      } catch (err) {
        setError(
          err instanceof ApiError
            ? err.detail
            : err instanceof Error
              ? err.message
              : "Sign-in could not be completed.",
        );
      }
    })();
  }, [auth0, completeAuth0Login]);

  useEffect(() => {
    // Already signed in (a stale callback URL, e.g. from history). Send them somewhere useful.
    if (!error && status === "authenticated") router.replace("/dashboard");
  }, [status, error, router]);

  return (
    <div className="centre-screen">
      <div className="card auth-card stack">
        <div className="brand" style={{ marginBottom: 14 }}>
          <span className="brand-mark">A</span> AutoClipper
        </div>
        {error ? (
          <>
            <h1>Sign-in failed</h1>
            <div className="banner" data-tone="bad" role="alert">
              {error}
            </div>
            <Link className="btn btn-primary" href="/login">
              Back to sign in
            </Link>
          </>
        ) : (
          <>
            <h1>Signing you in…</h1>
            <p className="sub" style={{ margin: 0 }}>
              Completing sign-in with your account provider.
            </p>
            <div className="spinner" aria-label="Loading" />
          </>
        )}
      </div>
    </div>
  );
}
