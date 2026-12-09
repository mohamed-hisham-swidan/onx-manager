import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { InfoPage } from "./InfoPage";
import type { SystemStatusResponse } from "@/types";

const { getSetupStatus } = vi.hoisted(() => ({ getSetupStatus: vi.fn() }));
vi.mock("@/services/api", () => ({ createAuthenticatedApi: () => ({ getSetupStatus }) }));

function renderInfoPage() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(<QueryClientProvider client={client}><InfoPage /></QueryClientProvider>);
}

describe("InfoPage", () => {
  it("shows live panel details and the project resource destinations", async () => {
    getSetupStatus.mockResolvedValue({
      initialized: true,
      user_count: 1,
      version: "0.1.0",
      deployment_profile: "local",
      advanced_mode_enabled: true,
      access_mode: "GLOBAL",
    } satisfies SystemStatusResponse);
    renderInfoPage();

    const runtime = screen.getByRole("region", { name: "Panel Runtime" });
    expect(await within(runtime).findByText("v0.1.0")).toBeInTheDocument();
    expect(within(runtime).getByText("Local Panel")).toBeInTheDocument();
    expect(within(runtime).getByText("Simple and Advanced")).toBeInTheDocument();
    expect(within(runtime).getByText("Invitation only")).toBeInTheDocument();

    expect(screen.getByRole("link", { name: "Discord Community & Support" })).toHaveAttribute("href", "https://discord.gg/8AfQMv4CH");
    expect(screen.getByRole("link", { name: "GitHub Repository" })).toHaveAttribute("href", "https://github.com/mohamed-hisham-swidan/onx-manager");
    expect(screen.getByRole("link", { name: "Documentation" })).toHaveAttribute("href", "https://github.com/mohamed-hisham-swidan/onx-manager/tree/master/docs");
  });

  it("keeps help links available when panel status cannot be loaded", async () => {
    getSetupStatus.mockRejectedValue(new Error("Panel offline"));
    renderInfoPage();
    expect(await screen.findByText("Panel status is unavailable.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: /discord/i })).toBeVisible();
  });
});
