import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes, useLocation } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { PluginMarketplacePage } from "./PluginMarketplacePage";

const searchMarketplaceGlobalMock = vi.fn();
const getMarketplaceProjectVersionsMock = vi.fn();

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      searchMarketplaceGlobal: searchMarketplaceGlobalMock,
      getMarketplaceProjectVersions: getMarketplaceProjectVersionsMock,
      listServers: vi.fn().mockResolvedValue([]),
      listSoftwareVersions: vi.fn().mockResolvedValue(["1.21.1", "1.20.1"]),
    }),
  };
});

function CreateServerStateProbe() {
  const location = useLocation();
  const state = location.state as {
    preselectedModpack?: {
      source: string;
      projectId: string;
      versionId: string;
      title: string;
      loader: string;
      minecraftVersion: string;
    };
  } | null;
  return (
    <div data-testid="create-server-state-probe">
      {JSON.stringify(state?.preselectedModpack ?? null)}
    </div>
  );
}

function renderMarketplace(initialEntry = "/marketplace") {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={[initialEntry]}>
        <Routes>
          <Route path="/marketplace" element={<PluginMarketplacePage />} />
          <Route path="/servers/create" element={<CreateServerStateProbe />} />
        </Routes>
      </MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("PluginMarketplacePage Modpacks tab", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    searchMarketplaceGlobalMock.mockImplementation(
      (_query: string, projectType?: string) => {
        if (projectType === "modpack") {
          return Promise.resolve({
            items: [
              {
                project_id: "pack-fo",
                slug: "fabulously-optimized",
                title: "Fabulously Optimized",
                description: "Fast Fabric modpack",
                author: "robotkoer",
                project_types: ["modpack"],
                downloads: 500000,
                follows: 12000,
                icon_url: "",
                latest_version_id: "ver-fo-21",
                categories: ["fabric"],
                loaders: ["fabric"],
              },
            ],
            total_hits: 1,
            offset: 0,
            limit: 20,
          });
        }
        return Promise.resolve({ items: [], total_hits: 0, offset: 0, limit: 20 });
      },
    );
    getMarketplaceProjectVersionsMock.mockResolvedValue({
      project_id: "pack-fo",
      versions: [
        {
          version_id: "ver-forge-legacy",
          project_id: "pack-fo",
          name: "Legacy Forge 1.16.5",
          version_number: "0.9.0",
          game_versions: ["1.16.5"],
          loaders: ["forge"],
          files: [
            {
              url: "https://cdn.modrinth.com/legacy.mrpack",
              filename: "legacy.mrpack",
              size_bytes: 1024,
              sha1: "a",
              sha512: "b",
              primary: true,
            },
          ],
          dependencies: [],
          version_type: "release",
        },
        {
          version_id: "ver-fo-21",
          project_id: "pack-fo",
          name: "FO 5.11.0",
          version_number: "5.11.0",
          game_versions: ["1.21.1"],
          loaders: ["fabric"],
          files: [
            {
              url: "https://cdn.modrinth.com/fo.mrpack",
              filename: "fo-5.11.0.mrpack",
              size_bytes: 204800,
              sha1: "c",
              sha512: "d",
              primary: true,
            },
          ],
          dependencies: [],
          version_type: "release",
        },
      ],
      selected: null,
      notice: "",
      notice_kind: "",
      total: 2,
    });
  });

  it("renders Plugins, Mods, and Modpacks tabs, disables unsupported Forge 1.16.5, and navigates to /servers/create with preselectedModpack", async () => {
    const user = userEvent.setup();
    renderMarketplace();

    expect(screen.getByRole("button", { name: "Plugins" })).toBeInTheDocument();
    expect(screen.getByRole("button", { name: "Mods" })).toBeInTheDocument();
    expect(screen.getByTestId("marketplace-tab-modpacks")).toBeInTheDocument();

    await user.click(screen.getByTestId("marketplace-tab-modpacks"));

    await waitFor(() =>
      expect(searchMarketplaceGlobalMock).toHaveBeenCalledWith(
        "",
        "modpack",
        20,
        0,
        undefined,
        undefined,
        undefined,
        undefined,
      ),
    );

    expect(await screen.findByText("Fabulously Optimized")).toBeInTheDocument();
    await user.click(screen.getByRole("button", { name: /Install/i }));

    expect(await screen.findByTestId("modpack-version-modal")).toBeInTheDocument();
    expect(
      await screen.findByTestId("marketplace-modpack-version-ver-forge-legacy"),
    ).toBeDisabled();
    expect(
      screen.getByTestId("marketplace-modpack-version-ver-fo-21"),
    ).toBeEnabled();

    await user.click(screen.getByTestId("modpack-version-create-server-btn"));

    const probe = await screen.findByTestId("create-server-state-probe");
    const parsed = JSON.parse(probe.textContent || "null");
    expect(parsed).toEqual({
      source: "modrinth",
      projectId: "pack-fo",
      versionId: "ver-fo-21",
      title: "Fabulously Optimized",
      versionNumber: "5.11.0",
      iconUrl: null,
      loader: "fabric",
      minecraftVersion: "1.21.1",
    });
  });
});
