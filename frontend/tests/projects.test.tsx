import React from "react";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { afterEach, describe, expect, it, vi } from "vitest";
import { api } from "../lib/api";

vi.mock("next/navigation", () => ({ useRouter: () => ({ push: vi.fn() }) }));
vi.mock("../lib/session", () => ({
  useSession: () => ({
    status: "authenticated",
    workspace: { id: "ws1", name: "Studio", role: "owner" },
    workspaces: [{ id: "ws1", name: "Studio", role: "owner" }],
  }),
}));
vi.mock("../lib/api", async (original) => ({
  ...(await original<typeof import("../lib/api")>()),
  api: vi.fn(),
}));

const { default: ProjectsPage } = await import("../app/projects/page");

afterEach(() => vi.mocked(api).mockReset());

describe("project creation", () => {
  it("offers exactly the caption styles the API reports, with human labels", async () => {
    vi.mocked(api).mockImplementation(async (path: string) => {
      if (path === "/api/v1/templates") {
        return [
          { key: "podcast", label: "Podcast", description: "Two-person conversation.", max_words_per_cue: 4 },
          { key: "news", label: "News", description: "Fast cuts.", max_words_per_cue: 7 },
        ];
      }
      return { items: [], next_cursor: null };
    });

    render(<ProjectsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "New project" }));

    const select = await screen.findByLabelText("Caption style");
    await waitFor(() => expect(select).toBeEnabled());
    const options = Array.from((select as HTMLSelectElement).options).map((o) => o.value);
    // The picker used to hard-code a list, which drifted from the templates on disk.
    expect(options).toEqual(["podcast", "news"]);
    expect(screen.getByText("Two-person conversation.")).toBeInTheDocument();
  });

  it("shows an empty state rather than a broken picker if the catalogue fails", async () => {
    vi.mocked(api).mockImplementation(async (path: string) => {
      if (path === "/api/v1/templates") throw new Error("offline");
      return { items: [], next_cursor: null };
    });

    render(<ProjectsPage />);
    fireEvent.click(await screen.findByRole("button", { name: "New project" }));
    const select = await screen.findByLabelText("Caption style");
    expect(select).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Create project" })).toBeDisabled();
  });
});
