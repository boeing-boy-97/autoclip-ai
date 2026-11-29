"use client";

import Link from "next/link";

import { Outage, outageFrom } from "@/components/Outage";
import { useSession } from "@/lib/session";

/**
 * The entry point.
 *
 * This used to redirect on `authenticated`/`anonymous` and do nothing otherwise — including
 * `error`, where it sat on "Starting…" with a spinner and never moved. A visitor whose API was
 * down saw an animation forever, with no text and no navigation. The redirect is now kept for the
 * states that have a destination, and the outage state renders an explanation instead of hanging.
 */
export default function IndexPage() {
  const { status, error, refresh, user } = useSession();

  if (status === "loading") {
    return (
      <div className="centre-screen">
        <div className="row dim">
          <span className="spinner" /> Starting…
        </div>
      </div>
    );
  }

  if (status === "error") {
    return (
      <div className="centre-screen">
        <Outage info={outageFrom(error)} onRetry={() => refresh()} />
      </div>
    );
  }

  if (status === "anonymous") {
    return (
      <div className="centre-screen">
        <div className="card stack auth-card" style={{ maxWidth: 420 }}>
          <div className="brand" style={{ marginBottom: 6 }}>
            <span className="brand-mark">A</span> AutoClipper
          </div>
          <h1 style={{ margin: 0, fontSize: 22 }}>Long recordings in. Vertical clips out.</h1>
          <p className="sub" style={{ margin: 0 }}>
            Upload a recording, let it find the moments worth keeping, and get captioned clips cut
            to the right shape — without scrubbing the timeline yourself.
          </p>
          <div className="row wrap" style={{ gap: 8 }}>
            <Link className="btn btn-primary" href="/register">
              Create an account
            </Link>
            <Link className="btn" href="/login">
              Sign in
            </Link>
          </div>
          <div className="faint">
            A workspace keeps your projects, jobs and clips together.
          </div>
        </div>
      </div>
    );
  }

  // Authenticated. `/dashboard` holds the real work; this page exists so a bare visit to the root
  // still lands somewhere useful instead of bouncing through a redirect.
  return (
    <div className="centre-screen">
      <div className="card stack auth-card" style={{ maxWidth: 460 }}>
        <div className="brand" style={{ marginBottom: 4 }}>
          <span className="brand-mark">A</span> AutoClipper
        </div>
        <h1 style={{ margin: 0, fontSize: 20 }}>
          Welcome back{user?.display_name ? `, ${user.display_name.split(" ")[0]}` : ""}.
        </h1>
        <p className="sub" style={{ margin: 0 }}>
          Pick up where you left off, or start a new recording.
        </p>
        <div className="row wrap" style={{ gap: 8 }}>
          <Link className="btn btn-primary" href="/dashboard">
            Open dashboard
          </Link>
          <Link className="btn" href="/projects">
            Projects
          </Link>
        </div>
      </div>
    </div>
  );
}
