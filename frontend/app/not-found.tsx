import Link from "next/link";

/**
 * Any URL the app does not have a screen for.
 *
 * Without this file Next serves its own bare "404 – This page could not be found." page: no
 * background, no navigation, no way back into the product. A mistyped clip link should not look
 * like a different website.
 */
export default function NotFound() {
  return (
    <div className="centre-screen">
      <div className="card stack auth-card" style={{ maxWidth: 420 }}>
        <div className="brand" style={{ marginBottom: 6 }}>
          <span className="brand-mark">A</span> AutoClipper
        </div>
        <div className="eyebrow">404</div>
        <h1 style={{ margin: 0, fontSize: 20 }}>This page does not exist</h1>
        <p className="sub" style={{ margin: 0 }}>
          The link may be mistyped, or whatever it pointed at has been removed.
        </p>
        <div className="row wrap" style={{ gap: 8 }}>
          <Link className="btn btn-primary" href="/dashboard">
            Back to dashboard
          </Link>
          <Link className="btn" href="/projects">
            Projects
          </Link>
        </div>
      </div>
    </div>
  );
}
