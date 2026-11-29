"use client";

import { useRouter } from "next/navigation";
import {
  createContext,
  useCallback,
  useContext,
  useEffect,
  useMemo,
  useRef,
  useState,
  type ReactNode,
} from "react";

import { ApiError, api, setCsrfToken } from "./api";
import { type Auth0Config, buildLogoutUrl } from "./auth0";
import { readPreference, writePreference } from "./preference";
import type { Session, WorkspaceSummary } from "./types";

/**
 * Why the session could not be established.
 *
 * Kept as its parts rather than a finished sentence: the screen that renders it needs the machine
 * code to tell "the API is down" from "the API answered badly", and needs the original detail to
 * quote it. Flattening to a string here is what forced every failure into one message.
 */
export type SessionFailure = {
  /** The API's machine-readable code, e.g. `upstream_unreachable` or `http_502`. */
  code: string | null;
  /** The API's own explanation, unedited. */
  detail: string | null;
  /** HTTP status when there was a response at all; null when the browser got nothing back. */
  status: number | null;
};

type SessionState = {
  status: "loading" | "anonymous" | "authenticated" | "error";
  error: SessionFailure | null;
  user: Session["user"] | null;
  workspace: WorkspaceSummary | null;
  workspaces: WorkspaceSummary[];
  login: (email: string, password: string) => Promise<void>;
  /** Exchange the Auth0 token obtained by the callback for an application session. */
  completeAuth0Login: (accessToken: string, returnTo?: string) => Promise<void>;
  register: (input: {
    email: string;
    password: string;
    display_name: string;
    workspace_name: string;
  }) => Promise<void>;
  logout: () => Promise<void>;
  /** Sign out of this application only, leaving the provider session intact. */
  logoutLocal: () => Promise<void>;
  /** Public provider settings. Null until loaded, and null when the provider is unavailable. */
  auth0: Auth0Config | null;
  /**
   * True when the provider settings could not be fetched, as opposed to the provider being turned
   * off. The two states look identical in `auth0` and only one of them is worth telling a user
   * about: "single sign-on is broken" is actionable, "single sign-on is not configured" is not.
   */
  auth0Error: boolean;
  /** Epoch ms of the last successful `/auth/me`, or null if it has never succeeded this tab. */
  lastOkAt: number | null;
  selectWorkspace: (workspaceId: string) => void;
  refresh: () => Promise<void>;
};

const SessionContext = createContext<SessionState | null>(null);
const WORKSPACE_KEY = "autoclip.workspace";

export function SessionProvider({ children }: { children: ReactNode }) {
  const router = useRouter();
  const [status, setStatus] = useState<SessionState["status"]>("loading");
  const [error, setError] = useState<SessionFailure | null>(null);
  const revision = useRef(0);
  const [user, setUser] = useState<Session["user"] | null>(null);
  const [workspaceId, setWorkspaceId] = useState<string | null>(null);
  // Public provider settings, fetched once. Held in state rather than imported so a single build
  // can be pointed at a different tenant by configuration alone.
  const [auth0, setAuth0] = useState<Auth0Config | null>(null);
  const [auth0Error, setAuth0Error] = useState(false);
  const [lastOkAt, setLastOkAt] = useState<number | null>(null);

  const workspaces = useMemo(() => user?.workspaces ?? [], [user]);
  const workspace = workspaces.find((w) => w.id === workspaceId) ?? workspaces[0] ?? null;

  const refresh = useCallback(async () => {
    const requestRevision = ++revision.current;
    setError(null);
    try {
      // `/auth/me` returns the user, not a session envelope: the CSRF token is re-published as a
      // readable cookie by the same response, so it is read from there rather than from a body.
      const user = await api<Session["user"]>("/api/v1/auth/me");
      if (requestRevision !== revision.current) return;
      setUser(user);
      setStatus("authenticated");
      setLastOkAt(Date.now());
      const remembered = readPreference(WORKSPACE_KEY);
      const valid = user.workspaces.some((w) => w.id === remembered);
      setWorkspaceId(valid ? remembered : (user.workspaces[0]?.id ?? null));
    } catch (error) {
      if (requestRevision !== revision.current) return;
      if (error instanceof ApiError && error.status === 401) {
        setCsrfToken(null);
        setUser(null);
        setStatus("anonymous");
      } else if (error instanceof ApiError) {
        // The API answered, but not usefully. Keep the code and detail: "could not verify your
        // session" is true of a 502 from the proxy, a 503 from a missing database and a 500 from
        // a bug alike, and tells whoever is looking at it nothing they can act on.
        setError({ code: error.code, detail: error.detail, status: error.status });
        setStatus("error");
      } else {
        // No response at all: the browser could not reach the app's own API route.
        setError({
          code: "network_error",
          detail: "The browser could not reach the app's own server.",
          status: null,
        });
        setStatus("error");
      }
    }
  }, []);

  useEffect(() => {
    void refresh();
  }, [refresh]);

  useEffect(() => {
    let cancelled = false;
    // A failure here must not break sign-in with a password: Auth0 being unreachable is a
    // degraded state, not a fatal one.
    api<Auth0Config>("/api/v1/auth/auth0/config")
      .then((config) => {
        if (cancelled) return;
        setAuth0(config);
        setAuth0Error(false);
      })
      .catch(() => {
        if (cancelled) return;
        setAuth0(null);
        setAuth0Error(true);
      });
    return () => {
      cancelled = true;
    };
  }, []);

  const login = useCallback(
    async (email: string, password: string) => {
      ++revision.current;
      const session = await api<Session>("/api/v1/auth/login", {
        method: "POST",
        body: { email, password },
      });
      setCsrfToken(session.csrf_token);
      setUser(session.user);
      setStatus("authenticated");
      setLastOkAt(Date.now());
      setWorkspaceId(session.user.workspaces[0]?.id ?? null);
      router.push("/dashboard");
    },
    [router],
  );

  const register = useCallback(
    async (input: {
      email: string;
      password: string;
      display_name: string;
      workspace_name: string;
    }) => {
      ++revision.current;
      const session = await api<Session>("/api/v1/auth/register", {
        method: "POST",
        body: input,
      });
      setCsrfToken(session.csrf_token);
      setUser(session.user);
      setStatus("authenticated");
      setLastOkAt(Date.now());
      setWorkspaceId(session.user.workspaces[0]?.id ?? null);
      router.push("/dashboard");
    },
    [router],
  );

  const completeAuth0Login = useCallback(
    async (accessToken: string, returnTo = "/dashboard") => {
      ++revision.current;
      // The token is verified server-side and immediately exchanged for the ordinary session
      // cookie. It is never stored: after this call the browser holds only HttpOnly cookies.
      const session = await api<Session>("/api/v1/auth/auth0/exchange", {
        method: "POST",
        body: { access_token: accessToken },
      });
      setCsrfToken(session.csrf_token);
      setUser(session.user);
      setStatus("authenticated");
      setWorkspaceId(session.user.workspaces[0]?.id ?? null);
      router.push(returnTo);
    },
    [router],
  );

  const logout = useCallback(async () => {
    ++revision.current;
    try { await api("/api/v1/auth/logout", { method: "POST" }); }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 401) throw error; }
    setCsrfToken(null);
    setUser(null);
    setStatus("anonymous");

    // Ending the local session is not the same as ending the provider's. Without this second step
    // the next `/authorize` completes silently from the Auth0 cookie, so a shared computer appears
    // to ignore the logout entirely.
    const providerLogout = auth0?.enabled ? buildLogoutUrl(auth0) : null;
    if (providerLogout) {
      window.location.assign(providerLogout);
      return;
    }
    router.push("/login");
  }, [router, auth0]);

  /** Sign out locally only — used when the provider logout URL is unavailable. */
  const logoutLocal = useCallback(async () => {
    ++revision.current;
    try { await api("/api/v1/auth/logout", { method: "POST" }); }
    catch (error) { if (!(error instanceof ApiError) || error.status !== 401) throw error; }
    setCsrfToken(null);
    setUser(null);
    setStatus("anonymous");
    router.push("/login");
  }, [router]);

  const selectWorkspace = useCallback((id: string) => {
    writePreference(WORKSPACE_KEY, id);
    setWorkspaceId(id);
  }, []);

  const value = useMemo<SessionState>(
    () => ({
      status,
      error,
      user,
      workspace,
      workspaces,
      login,
      register,
      logout,
      logoutLocal,
      completeAuth0Login,
      auth0,
      auth0Error,
      lastOkAt,
      selectWorkspace,
      refresh,
    }),
    [
      status,
      error,
      user,
      workspace,
      workspaces,
      login,
      register,
      logout,
      logoutLocal,
      completeAuth0Login,
      selectWorkspace,
      refresh,
      auth0,
      auth0Error,
      lastOkAt,
    ],
  );

  return <SessionContext.Provider value={value}>{children}</SessionContext.Provider>;
}

export function useSession(): SessionState {
  const ctx = useContext(SessionContext);
  if (!ctx) throw new Error("useSession must be used inside <SessionProvider>");
  return ctx;
}
