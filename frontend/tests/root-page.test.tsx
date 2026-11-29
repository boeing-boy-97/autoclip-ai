import React from "react";
import { render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";

import { ApiError, api } from "../lib/api";
import { Outage, outageFrom } from "../components/Outage";
import IndexPage from "../app/page";
import { SessionProvider } from "../lib/session";

const navigation = vi.hoisted(() => ({ push: vi.fn(), replace: vi.fn() }));
vi.mock("next/navigation", () => ({
  useRouter: () => navigation,
  usePathname: () => "/",
}));
vi.mock("../lib/api", async (original) => ({
  ...(await original<typeof import("../lib/api")>()),
  api: vi.fn(),
}));

afterEach(() => {
  vi.restoreAllMocks();
  navigation.replace.mockReset();
});

function renderIndex() {
  return render(
    <SessionProvider>
      <IndexPage />
    </SessionProvider>,
  );
}

describe("the root screen never hangs", () => {
  it("renders an explanation, not a spinner, when the API is unreachable", async () => {
    vi.mocked(api).mockImplementation((path: string) => {
      if (path === "/api/v1/auth/me") {
        return Promise.reject(
          new ApiError(502, "upstream_unreachable", "the API could not be reached."),
        );
      }
      return Promise.reject(new ApiError(502, "upstream_unreachable", "down"));
    });

    renderIndex();

    expect(await screen.findByText("The server is not responding")).toBeInTheDocument();
    // The old page left "Starting…" on screen forever. It must be gone once the error resolves.
    await waitFor(() => expect(screen.queryByText(/Starting…/)).not.toBeInTheDocument());
    // And it must offer a way forward rather than a dead end.
    expect(screen.getByRole("button", { name: /try again/i })).toBeInTheDocument();
    expect(screen.getByText("upstream_unreachable")).toBeInTheDocument();
  });

  it("does not report a rejected password as an outage, and vice versa", async () => {
    vi.mocked(api).mockImplementation((path: string) => {
      if (path === "/api/v1/auth/me") {
        return Promise.reject(new ApiError(401, "unauthorized", "no session"));
      }
      return Promise.reject(new ApiError(503, "unavailable", "provider down"));
    });

    renderIndex();

    // Anonymous is a destination, not an error: the landing page shows sign-in affordances.
    expect(await screen.findByText(/Long recordings in/i)).toBeInTheDocument();
    expect(screen.queryByText(/not responding/i)).not.toBeInTheDocument();
    expect(screen.getByRole("link", { name: /create an account/i })).toBeInTheDocument();
  });

  it("gives a signed-in visitor somewhere to go instead of redirecting blind", async () => {
    vi.mocked(api).mockImplementation((path: string) => {
      if (path === "/api/v1/auth/me") {
        return Promise.resolve({
          id: "u1",
          display_name: "Ada Lovelace",
          email: "ada@example.com",
          workspaces: [{ id: "w1", name: "Studio", role: "owner" }],
        });
      }
      return Promise.reject(new ApiError(401, "unauthorized", "none"));
    });

    renderIndex();

    expect(await screen.findByText(/Welcome back, Ada\./)).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /open dashboard/i })).toHaveAttribute(
      "href",
      "/dashboard",
    );
  });
});

describe("outageFrom", () => {
  it("names the specific failure it was given", () => {
    expect(outageFrom({ code: "upstream_unreachable" }).title).toBe(
      "The server is not responding",
    );
    expect(outageFrom({ code: "upstream_timeout" }).title).toBe(
      "The server took too long to answer",
    );
    expect(outageFrom({ code: "network_error" }).title).toBe(
      "The app could not reach itself",
    );
  });

  it("falls back to a neutral title and keeps the API's own detail", () => {
    const info = outageFrom({ code: "http_500", detail: "database unavailable" });
    expect(info.title).toBe("The app could not verify your session");
    expect(info.detail).toBe("database unavailable");
  });

  it("invents nothing when there is no error to describe", () => {
    const info = outageFrom(null);
    expect(info.detail).toBeNull();
    expect(info.code).toBeNull();
  });
});

describe("Outage", () => {
  it("quotes the detail verbatim and reports a retry in progress", () => {
    const onRetry = vi.fn();
    const { rerender } = render(
      <Outage
        info={{ title: "The server is not responding", detail: "the API could not be reached.", code: "upstream_unreachable" }}
        onRetry={onRetry}
      />,
    );
    expect(screen.getByText("the API could not be reached.")).toBeInTheDocument();
    expect(screen.getByText("upstream_unreachable")).toBeInTheDocument();

    rerender(
      <Outage
        info={{ title: "The server is not responding" }}
        onRetry={onRetry}
        retrying
      />,
    );
    const button = screen.getByRole("button", { name: /checking/i });
    expect(button).toBeDisabled();
  });
});

describe("the login screen", () => {
  it("shows the outage instead of a form that cannot possibly work", async () => {
    vi.mocked(api).mockImplementation((path: string) => {
      if (path === "/api/v1/auth/me") {
        return Promise.reject(
          new ApiError(504, "upstream_timeout", "the API did not answer in time"),
        );
      }
      return Promise.reject(new ApiError(504, "upstream_timeout", "timeout"));
    });

    const { default: LoginPage } = await import("../app/login/page");
    render(
      <SessionProvider>
        <LoginPage />
      </SessionProvider>,
    );

    expect(
      await screen.findByText("The server took too long to answer"),
    ).toBeInTheDocument();
    // A password form here would submit into the void and blame the user's credentials.
    expect(screen.queryByLabelText("Password")).not.toBeInTheDocument();
    expect(screen.queryByRole("button", { name: /^sign in$/i })).not.toBeInTheDocument();
  });

  it("keeps the form when the visitor is simply signed out", async () => {
    vi.mocked(api).mockImplementation((path: string) => {
      if (path === "/api/v1/auth/me") {
        return Promise.reject(new ApiError(401, "unauthorized", "no session"));
      }
      // Provider disabled is not an error state.
      return Promise.resolve({ enabled: false, allow_local: true });
    });

    const { default: LoginPage } = await import("../app/login/page");
    render(
      <SessionProvider>
        <LoginPage />
      </SessionProvider>,
    );

    expect(await screen.findByLabelText("Password")).toBeInTheDocument();
    expect(screen.getByRole("button", { name: /^sign in$/i })).toBeInTheDocument();
  });
});
