import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { fireEvent, render, screen, within } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { describe, expect, it, vi, beforeEach } from "vitest";
import { InfoPage } from "./InfoPage";
import { DISCORD_URL, DOCUMENTATION_URL, GITHUB_URL } from "./communityLinks";
import type { SystemStatusResponse } from "@/types";

const { getSetupStatus, health, getHostResources } = vi.hoisted(() => ({
  getSetupStatus: vi.fn(),
  health: vi.fn(),
  getHostResources: vi.fn(),
}));
vi.mock("@/services/api", () => ({
  createAuthenticatedApi: () => ({ getSetupStatus, health, getHostResources }),
}));

const HEALTH = {
  status: "ok",
  version: "0.1.1",
  database: "connected",
  uptime_seconds: 3900,
  docker: true,
};

const HOST = {
  total_cpus: 8,
  total_ram_mb: 16384,
  disk_total_bytes: 100 * 1024 * 1024 * 1024,
  disk_free_bytes: 40 * 1024 * 1024 * 1024,
  disk_used_bytes: 60 * 1024 * 1024 * 1024,
  disk_path: "/srv/onx/private-data",
  allocations: [{ id: "srv-1", name: "SecretServerName" }],
};

function renderInfoPage(props?: { supportDonationUrl?: string | null }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <MemoryRouter>
        <InfoPage {...props} />
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

const STATUS = {
  initialized: true,
  user_count: 1,
  version: "0.1.1",
  deployment_profile: "local",
  advanced_mode_enabled: true,
  access_mode: "GLOBAL",
} satisfies SystemStatusResponse;

function expectSafeExternalLink(link: HTMLElement, href: string) {
  expect(link).toHaveAttribute("href", href);
  expect(link).toHaveAttribute("target", "_blank");
  expect(link).toHaveAttribute("rel", "noopener noreferrer");
}

describe("InfoPage", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    health.mockResolvedValue(HEALTH);
    getHostResources.mockResolvedValue(HOST);
  });

  it("shows live panel details and the project resource destinations", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();

    const runtime = screen.getByRole("region", { name: "Panel Runtime" });
    expect(await within(runtime).findByText("v0.1.1")).toBeInTheDocument();
    expect(within(runtime).getByText("Local Panel")).toBeInTheDocument();
    expect(within(runtime).getByText("AGPL-3.0")).toBeInTheDocument();
    expect(within(runtime).getByText("Panel version")).toBeInTheDocument();
    expect(within(runtime).getByText("Deployment")).toBeInTheDocument();
    expect(within(runtime).getByText("License")).toBeInTheDocument();
    expect(within(runtime).queryByText("Server modes")).not.toBeInTheDocument();
    expect(within(runtime).queryByText("Simple and Advanced")).not.toBeInTheDocument();
    expect(within(runtime).queryByText("Panel access")).not.toBeInTheDocument();
    expect(within(runtime).queryByText("Invitation only")).not.toBeInTheDocument();

    expect(screen.getByText(/self-hosted panel for running Minecraft servers/)).toBeInTheDocument();

    const discord = screen.getByRole("link", { name: "Discord" });
    expectSafeExternalLink(discord, DISCORD_URL);
    expect(discord.innerHTML).toContain("#5865F2");

    const github = screen.getByRole("link", { name: "GitHub Repository" });
    expectSafeExternalLink(github, GITHUB_URL);
    expect(github.querySelector("svg")).not.toBeNull();
    expect(github.innerHTML).toContain("currentColor");

    const documentation = screen.getByRole("link", { name: "Documentation" });
    expectSafeExternalLink(documentation, DOCUMENTATION_URL);
    expect(documentation.querySelector("svg")).not.toBeNull();
  });

  it("keeps help links available when panel status cannot be loaded", async () => {
    getSetupStatus.mockRejectedValue(new Error("Panel offline"));
    renderInfoPage();
    expect(await screen.findByText("Panel status is unavailable.")).toBeInTheDocument();
    expect(screen.getByRole("link", { name: "Discord" })).toBeVisible();
    expect(screen.getByRole("link", { name: "GitHub Repository" })).toBeVisible();
    expect(screen.getByRole("link", { name: "Documentation" })).toBeVisible();
  });

  it("shows the star and feedback note while no donation URL is configured", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();

    const support = screen.getByRole("region", { name: "Support the project" });
    expect(await within(support).findByText(/free and open source/)).toBeInTheDocument();
    expect(within(support).queryByRole("link", { name: /support on ko-fi/i })).not.toBeInTheDocument();
    for (const link of within(support).getAllByRole("link")) {
      expect(link).not.toHaveAttribute("href", "#");
    }

    const star = within(support).getByRole("link", { name: "Star the GitHub repository" });
    expectSafeExternalLink(star, GITHUB_URL);

    const feedback = within(support).getByRole("link", { name: "Share feedback on Discord" });
    expectSafeExternalLink(feedback, DISCORD_URL);
  });

  it("shows the Ko-fi support button when a donation URL is configured", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage({ supportDonationUrl: "https://ko-fi.com/onxmanager" });

    const support = await screen.findByRole("region", { name: "Support the project" });
    const kofi = within(support).getByRole("link", { name: /support on ko-fi/i });
    expectSafeExternalLink(kofi, "https://ko-fi.com/onxmanager");
    expect(kofi.innerHTML).toContain("#FF5E5B");
    expect(within(support).queryByRole("link", { name: "Star the GitHub repository" })).not.toBeInTheDocument();
  });

  it("opens directly with the ONX Manager brand without a redundant Info header", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();

    expect(screen.queryByRole("heading", { name: "Info" })).not.toBeInTheDocument();
    expect(screen.queryByText("About this panel and where to get help.")).not.toBeInTheDocument();
    expect(await screen.findByRole("heading", { name: "ONX Manager" })).toBeInTheDocument();
  });

  it("does not duplicate the unofficial-project notice shown in the sidebar", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();
    expect(await screen.findByRole("heading", { name: "ONX Manager" })).toBeInTheDocument();
    expect(
      screen.queryByText(/not affiliated with or endorsed by Mojang or Microsoft/),
    ).not.toBeInTheDocument();
  });

  it("copies only validated display fields without paths, server names, or untrusted values", async () => {
    const writeText = vi.fn().mockResolvedValue(undefined);
    Object.assign(navigator, { clipboard: { writeText } });
    getSetupStatus.mockResolvedValue({
      ...STATUS,
      version: "0.1.1",
      deployment_profile: "local",
    } as SystemStatusResponse);
    renderInfoPage();

    expect(await screen.findByText("v0.1.1")).toBeInTheDocument();
    fireEvent.click(screen.getByRole("button", { name: /Copy diagnostics/i }));

    expect(writeText).toHaveBeenCalled();
    const copied = String(writeText.mock.calls[0][0]);
    expect(copied).toContain("Panel version: v0.1.1");
    expect(copied).toContain("Deployment: Local Panel");
    expect(copied).toContain("License: AGPL-3.0");
    expect(copied).not.toContain("/srv/onx/private-data");
    expect(copied).not.toContain("SecretServerName");
    expect(copied).not.toContain("disk_path");
  });

  it("shows panel shortcuts linking to settings, backups, and servers", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();

    expect(await screen.findByRole("heading", { name: "ONX Manager" })).toBeInTheDocument();
    const shortcuts = screen.getByRole("navigation", { name: "Panel shortcuts" });
    expect(within(shortcuts).getByRole("link", { name: /Appearance & Settings/i })).toHaveAttribute(
      "href",
      "/settings?tab=appearance",
    );
    expect(within(shortcuts).getByRole("link", { name: /Backups/i })).toHaveAttribute(
      "href",
      "/backups",
    );
    expect(within(shortcuts).getByRole("link", { name: /Servers/i })).toHaveAttribute(
      "href",
      "/servers",
    );
  });
});
