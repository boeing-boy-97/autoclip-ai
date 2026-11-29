"use client";

/**
 * Shown when the browser is working but the API is not answering.
 *
 * The failure this replaces was a bare sentence and a Retry button. That is accurate and useless:
 * a visitor cannot tell whether they did something wrong, whether it will fix itself, or who runs
 * the service. This panel says which of those is true, what is known about the cause, and the one
 * action that actually helps. It is presentational — it makes no requests and invents nothing.
 */

export type OutageInfo = {
  /** Short phrase for the title, e.g. "The server is not responding". */
  title: string;
  /** The API's own explanation, when it gave one. Rendered verbatim. */
  detail?: string | null;
  /** The machine-readable code (`upstream_unreachable`, `http_502`, …), shown as evidence. */
  code?: string | null;
  /** How long ago the app last got a good response, if it ever did. */
  lastOkAgo?: string | null;
};

function Shape() {
  // Marks the panel as an operator-facing status view rather than a form error.
  return (
    <div
      className="brand-mark"
      aria-hidden="true"
      style={{ width: 36, height: 36, borderRadius: 10, fontSize: 16, flex: "none" }}
    >
      !
    </div>
  );
}

export function Outage({
  info,
  onRetry,
  retrying = false,
}: {
  info: OutageInfo;
  onRetry: () => void | Promise<void>;
  retrying?: boolean;
}) {
  return (
    <div className="card stack" role="alert" style={{ maxWidth: 520, width: "100%" }}>
      <div className="row" style={{ alignItems: "flex-start", gap: 12 }}>
        <Shape />
        <div style={{ minWidth: 0 }}>
          <h1 style={{ fontSize: 18, margin: "2px 0 4px" }}>{info.title}</h1>
          <div className="faint">AutoClipper AI could not establish your session.</div>
        </div>
      </div>

      {info.detail && (
        <div className="banner" data-tone="warn">
          <div>{info.detail}</div>
        </div>
      )}

      {(info.code || info.lastOkAgo) && (
        <div className="stack" style={{ gap: 6 }}>
          {info.code && (
            <div className="row-between">
              <span className="faint">Error code</span>
              <span className="mono">{info.code}</span>
            </div>
          )}
          {info.lastOkAgo && (
            <div className="row-between">
              <span className="faint">Last successful response</span>
              <span className="mono">{info.lastOkAgo}</span>
            </div>
          )}
        </div>
      )}

      <div className="stack" style={{ gap: 8 }}>
        <div className="eyebrow">Why this happens</div>
        <p className="hint" style={{ margin: 0 }}>
          This usually means the backend service is stopped, restarting, or not yet pointed at by
          this deployment. The app can still load in that state, but it has nothing to sign you in
          against, so it stops here rather than pretending otherwise.
        </p>
      </div>

      <div className="row wrap" style={{ gap: 8 }}>
        <button
          className="btn btn-primary"
          onClick={() => void onRetry()}
          disabled={retrying}
        >
          {retrying ? (
            <>
              <span className="spinner" /> Checking…
            </>
          ) : (
            "Try again"
          )}
        </button>
        <a className="btn btn-ghost" href="/login">
          Sign-in page
        </a>
      </div>

      <div className="faint">
        If this page is a deployment you look after, the cause is on the server side — check that
        the API is running and that this deployment can reach it.
      </div>
    </div>
  );
}

/** 401-with-a-server-error is the normal shape of "no backend": the session call never learned
 *  whether the visitor is signed in. Keep the strongest signal the API gave and never invent one. */
export function outageFrom(error: {
  code?: string | null;
  detail?: string | null;
} | null): OutageInfo {
  const code = error?.code ?? null;
  const title =
    code === "upstream_timeout"
      ? "The server took too long to answer"
      : code === "upstream_unreachable"
        ? "The server is not responding"
        : code === "network_error"
          ? "The app could not reach itself"
          : "The app could not verify your session";
  return { title, detail: error?.detail ?? null, code };
}
