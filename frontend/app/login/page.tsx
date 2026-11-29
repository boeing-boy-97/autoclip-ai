"use client";

import Link from "next/link";
import { useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { Outage, outageFrom } from "@/components/Outage";
import { ApiError } from "@/lib/api";
import { beginLogin } from "@/lib/auth0";
import { useSession } from "@/lib/session";

export default function LoginPage() {
  const { login, status, auth0, error: sessionError, refresh, auth0Error } = useSession();
  const router = useRouter();
  const [email, setEmail] = useState("");
  const [password, setPassword] = useState("");
  const [error, setError] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [providerBusy, setProviderBusy] = useState(false);

  // When the provider is the only way in, the password form is not rendered at all — a form that
  // always answers 401 is worse than no form.
  const localAllowed = auth0 ? auth0.allow_local : true;

  async function startProviderSignIn() {
    if (!auth0) return;
    setError(null);
    setProviderBusy(true);
    try {
      await beginLogin(auth0, "/dashboard");
    } catch (err) {
      setProviderBusy(false);
      setError(
        err instanceof Error
          ? err.message
          : "Could not start sign-in with your provider.",
      );
    }
  }

  useEffect(() => {
    if (status === "authenticated") router.replace("/dashboard");
  }, [status, router]);

  async function submit(event: React.FormEvent) {
    event.preventDefault();
    setError(null);
    setBusy(true);
    try {
      await login(email, password);
    } catch (err) {
      setError(
        err instanceof ApiError
          ? err.detail
          : "The app could not reach its server. Check your connection and try again.",
      );
    } finally {
      setBusy(false);
    }
  }

  // A 5xx is not a rejected password. Saying "invalid credentials" here — or rendering a form
  // that cannot possibly succeed — is the misleading failure this page used to have.
  if (status === "error" && sessionError) {
    return <Outage info={outageFrom(sessionError)} onRetry={() => refresh()} />;
  }

  return (
    <form className="card auth-card stack" onSubmit={submit}>
      <div>
        <div className="brand" style={{ marginBottom: 14 }}>
          <span className="brand-mark">A</span> AutoClipper
        </div>
        <h1>Sign in</h1>
        <p className="sub" style={{ margin: "4px 0 0" }}>
          Turn a long recording into vertical clips.
        </p>
      </div>

      {error && (
        <div className="banner" data-tone="bad" role="alert">
          {error}
        </div>
      )}

      {auth0Error && (
        <div className="banner" data-tone="warn" role="status">
          <div>
            Single sign-on is unavailable right now. Signing in with your email still works.
          </div>
        </div>
      )}

      {auth0?.enabled && (
        <>
          <button
            className="btn"
            type="button"
            onClick={startProviderSignIn}
            disabled={providerBusy || busy}
          >
            {providerBusy ? (
              <>
                <span className="spinner" /> Redirecting…
              </>
            ) : (
              "Continue with Auth0"
            )}
          </button>
          {localAllowed && (
            <div className="faint" style={{ textAlign: "center" }}>
              or sign in with your email
            </div>
          )}
        </>
      )}

      {localAllowed && (
        <div className="field">
          <label className="label" htmlFor="email">
            Email
          </label>
          <input
            id="email"
            className="input"
            type="email"
            autoComplete="email"
            required
            value={email}
            onChange={(e) => setEmail(e.target.value)}
          />
        </div>
      )}

      {localAllowed && (
        <div className="field">
          <label className="label" htmlFor="password">
            Password
          </label>
          <input
            id="password"
            className="input"
            type="password"
            autoComplete="current-password"
            required
            value={password}
            onChange={(e) => setPassword(e.target.value)}
          />
        </div>
      )}

      {localAllowed && (
        <button
          className="btn btn-primary"
          type="submit"
          disabled={busy || providerBusy}
        >
          {busy ? (
            <>
              <span className="spinner" /> Signing in…
            </>
          ) : (
            "Sign in"
          )}
        </button>
      )}

      <div className="faint" style={{ textAlign: "center" }}>
        No account?{" "}
        <Link href="/register" style={{ color: "var(--accent)" }}>
          Create one
        </Link>
      </div>
    </form>
  );
}
