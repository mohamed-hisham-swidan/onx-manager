import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { render, screen, within } from "@testing-library/react";
import { describe, expect, it, vi } from "vitest";
import { InfoPage } from "./InfoPage";
import { DISCORD_URL, DOCUMENTATION_URL, GITHUB_URL } from "./communityLinks";
import type { SystemStatusResponse } from "@/types";

const { getSetupStatus } = vi.hoisted(() => ({ getSetupStatus: vi.fn() }));
vi.mock("@/services/api", () => ({ createAuthenticatedApi: () => ({ getSetupStatus }) }));

function renderInfoPage(props?: { supportDonationUrl?: string | null }) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } });
  render(
    <QueryClientProvider client={client}>
      <InfoPage {...props} />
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

  it("shows the unofficial-project notice", async () => {
    getSetupStatus.mockResolvedValue(STATUS);
    renderInfoPage();
    expect(
      await screen.findByText(/not affiliated with or endorsed by Mojang or Microsoft/),
    ).toBeInTheDocument();
  });
});
