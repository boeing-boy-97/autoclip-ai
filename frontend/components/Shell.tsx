"use client";

import Link from "next/link";
import { usePathname, useRouter } from "next/navigation";
import { useEffect, useState } from "react";

import { Outage, outageFrom } from "@/components/Outage";
import { relativePast } from "@/lib/format";
import { useSession } from "@/lib/session";

const NAV = [
  { href: "/dashboard", label: "Dashboard" },
  { href: "/projects", label: "Projects" },
  { href: "/jobs", label: "Jobs" },
];

// `/callback` is public because it runs *before* a session exists: the whole point of that page is
// to exchange a provider code for one. It is exempt from the redirect-to-login guard, and the
// page itself sends an authenticated visitor on to the dashboard.
const PUBLIC_PATHS = ["/login", "/register", "/callback"];

/**
 * The signed-in avatar.
 *
 * When the provider supplies a picture it is rendered directly; otherwise initials are drawn from
 * the display name. `referrerPolicy="no-referrer"` matters: the image URL comes from Auth0 and is
 * a third-party request, so it must not leak the page the user is looking at.
 */
function Avatar({ name, src }: { name: string; src?: string | null }) {
  const initials = name
    .split(/\s+/)
    .filter(Boolean)
    .slice(0, 2)
    .map((part) => part[0]?.toUpperCase() ?? "")
    .join("");
  if (src) {
    return (
      // A remote avatar; next/image would require every tenant's CDN domain in next.config at
      // build time, which defeats the whole point of runtime tenant configuration.
      // eslint-disable-next-line @next/next/no-img-element
      <img
        className="avatar"
        src={src}
        alt=""
        width={28}
        height={28}
        referrerPolicy="no-referrer"
        style={{ borderRadius: "50%", flexShrink: 0 }}
      />
    );
  }
  return (
    <span className="avatar avatar-initials" aria-hidden="true">
      {initials || "?"}
    </span>
  );
}

export function Shell({ children }: { children: React.ReactNode }) {
  const {
    status,
    error: sessionError,
    refresh,
    user,
    workspace,
    workspaces,
    logout,
    selectWorkspace,
    lastOkAt,
  } = useSession();
  const [retrying, setRetrying] = useState(false);
  const [logoutError, setLogoutError] = useState<string | null>(null);
  const [signingOut, setSigningOut] = useState(false);
  const pathname = usePathname();
  const router = useRouter();
  const isPublic = PUBLIC_PATHS.includes(pathname);

  useEffect(() => {
    if (status === "anonymous" && !isPublic) router.replace("/login");
    if (status === "authenticated" && isPublic) router.replace("/dashboard");
  }, [status, isPublic, router]);

  if (isPublic) return <div className="centre-screen">{children}</div>;

  if (status === "loading") {
    return (
      <div className="centre-screen">
        <div className="row dim">
          <span className="spinner" /> Loading your workspace…
        </div>
      </div>
    );
  }

  if (status === "error") {
    return (
      <div className="centre-screen">
        <Outage
          info={{
            ...outageFrom(sessionError),
            lastOkAgo: lastOkAt ? relativePast(new Date(lastOkAt).toISOString()) : null,
          }}
          retrying={retrying}
          onRetry={async () => {
            setRetrying(true);
            try {
              await refresh();
            } finally {
              setRetrying(false);
            }
          }}
        />
      </div>
    );
  }

  if (status === "anonymous") {
    return (
      <div className="centre-screen">
        <div className="row dim">
          <span className="spinner" /> Redirecting to sign in…
        </div>
      </div>
    );
  }

  return (
    <div className="shell">
      <aside className="sidebar">
        <Link href="/dashboard" className="brand">
          <span className="brand-mark">A</span> AutoClipper
        </Link>

        <nav className="nav" aria-label="Main navigation">
          {NAV.map((item) => (
            <Link
              aria-current={pathname === item.href ? "page" : undefined}
              key={item.href}
              href={item.href}
              data-active={pathname === item.href || pathname.startsWith(`${item.href}/`)}
            >
              {item.label}
            </Link>
          ))}
        </nav>

        <div className="sidebar-foot">
          {user && (
            <div className="row" style={{ gap: 8, marginBottom: 10 }}>
              <Avatar name={user.display_name} src={user.picture_url} />
              <div className="truncate" style={{ minWidth: 0 }}>
                <div className="truncate" style={{ fontWeight: 600, fontSize: 13 }}>
                  {user.display_name}
                </div>
                <div className="faint truncate" style={{ fontSize: 12 }}>
                  {user.email}
                </div>
              </div>
            </div>
          )}
          {workspaces.length > 1 ? (
            <select
              className="select"
              value={workspace?.id ?? ""}
              onChange={(event) => selectWorkspace(event.target.value)}
              aria-label="Workspace"
            >
              {workspaces.map((w) => (
                <option key={w.id} value={w.id}>
                  {w.name}
                </option>
              ))}
            </select>
          ) : (
            <div className="faint truncate">{workspace?.name}</div>
          )}
          {logoutError && <div role="alert" className="error-text">{logoutError}</div>}
          <button className="btn btn-sm" disabled={signingOut} onClick={async () => {
            setSigningOut(true);
            setLogoutError(null);
            try { await logout(); }
            catch { setLogoutError("Sign out failed. Please try again."); }
            finally { setSigningOut(false); }
          }}>
            {signingOut ? "Signing out…" : "Sign out"}
          </button>
        </div>
      </aside>

      <main className="main" key={`${workspace?.id}:${pathname}`}>{children}</main>
    </div>
  );
}
