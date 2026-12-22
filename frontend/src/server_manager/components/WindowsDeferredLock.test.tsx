import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, waitFor } from "@testing-library/react";
import { MemoryRouter } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { UpgradesModeTab } from "@/server_manager/components/server-settings/UpgradesModeTab";
import { SafeUpgradeWizardModal } from "@/server_manager/components/p55/SafeUpgradeWizardModal";
import { ModpackInstallWizardModal } from "@/server_manager/components/p55/ModpackInstallWizardModal";
import { ModpackVersionModal } from "@/server_manager/components/ModpackVersionModal";
import { PluginMarketplacePage } from "@/server_manager/pages/PluginMarketplacePage";
import { ServerModsPage } from "@/server_manager/pages/ServerModsPage";
import type { ServerDetailResponse, ServerResponse } from "@/server_manager/types";
import type { PluginSearchResultResponse } from "@/types";

const getSetupStatusMock = vi.fn();
const listServerUpgradesMock = vi.fn().mockResolvedValue({ active_upgrade: null, items: [] });
const getMarketplaceProjectVersionsMock = vi.fn().mockResolvedValue({ versions: [] });

vi.mock("@/services/api", async () => {
  const actual = await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    createAuthenticatedApi: () => ({
      getSetupStatus: getSetupStatusMock,
      listServerUpgrades: listServerUpgradesMock,
      getMarketplaceProjectVersions: getMarketplaceProjectVersionsMock,
      getServerP55Settings: vi.fn().mockResolvedValue({
        health_gate_boot_timeout_seconds: 120,
        install_optional_server_files: true,
        allow_experimental_paper_builds: false,
        download_host_allowlist: [],
      }),
    }),
  };
});

vi.mock("@/server_manager/hooks/usePlugins", async () => {
  const actual = await vi.importActual<typeof import("@/server_manager/hooks/usePlugins")>(
    "@/server_manager/hooks/usePlugins",
  );
  return {
    ...actual,
    useMarketplaceSearchGlobal: () => ({
      data: { items: [], total_hits: 0, offset: 0, limit: 12 },
      isLoading: false,
      isFetching: false,
      isError: false,
    }),
    useMarketplaceSearch: () => ({
      data: { items: [], total_hits: 0, offset: 0, limit: 12 },
      isLoading: false,
      isFetching: false,
      isError: false,
    }),
    usePluginsList: () => ({ data: [], isLoading: false, error: null }),
    useUploadPluginOrMod: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useToggleModState: () => ({ mutateAsync: vi.fn(), isPending: false }),
    useUninstallPlugin: () => ({ mutateAsync: vi.fn(), isPending: false }),
  };
});

const mockServers: ServerResponse[] = [
  {
    server_id: "srv-1",
    name: "Fabric One",
    server_type: "fabric",
    minecraft_version: "1.21.1",
    status: "stopped",
    port: 25565,
    mode: "simple",
    provider: "docker",
  } as unknown as ServerResponse,
];

vi.mock("@/server_manager/hooks/useServers", async () => {
  const actual = await vi.importActual<typeof import("@/server_manager/hooks/useServers")>(
    "@/server_manager/hooks/useServers",
  );
  return {
    ...actual,
    useServersList: () => ({ data: mockServers, isLoading: false }),
  };
});

vi.mock("@/server_manager/components/servers/serversUtils", () => ({
  useFleetPermissions: () => ({
    canWrite: () => true,
    canManagePlugins: () => true,
    canManageVersioning: () => true,
    canConsole: () => true,
    canPower: () => true,
    canViewExposure: () => true,
  }),
}));

vi.mock("@/server_manager/context/ServerBranchContext", () => ({
  useServerBranchContext: () => null,
}));

vi.mock("@/operations/hooks/useServerActiveOperation", () => ({
  useServerActiveOperation: () => ({ isServerLocked: false, lockLabel: null }),
}));

vi.mock("@/server_manager/components/ServerModeConversionCard", () => ({
  ServerModeConversionCard: () => <div data-testid="mock-conversion-card" />,
}));

vi.mock("@/server_manager/components/p55/ServerP55SettingsCard", () => ({
  ServerP55SettingsCard: () => <div data-testid="mock-p55-settings" />,
}));

const SAMPLE_SERVER: ServerDetailResponse = {
  server_id: "srv-1",
  name: "Fabric One",
  server_type: "fabric",
  minecraft_version: "1.21.1",
  status: "stopped",
  port: 25565,
  mode: "simple",
  provider: "docker",
} as ServerDetailResponse;

const SAMPLE_MODPACK: PluginSearchResultResponse = {
  project_id: "pack-1",
  slug: "fabulously-optimized",
  title: "Fabulously Optimized",
  description: "Fast Fabric modpack",
  author: "robotkoer",
  project_types: ["modpack"],
  downloads: 1000,
  follows: 100,
  icon_url: null,
  latest_version_id: "ver-1",
  categories: ["optimization"],
  loaders: ["fabric"],
  client_side: "required",
  server_side: "optional",
  date_modified: "2026-01-01T00:00:00Z",
  color: null,
};

function renderWithProviders(ui: React.ReactElement, initialEntries = ["/"]) {
  const qc = new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
  return render(
    <QueryClientProvider client={qc}>
      <MemoryRouter initialEntries={initialEntries}>{ui}</MemoryRouter>
    </QueryClientProvider>,
  );
}

describe("Windows deferred UI locks (advanced_mode_enabled === false vs true)", () => {
  beforeEach(() => {
    vi.clearAllMocks();
  });

  it("locks UpgradesModeTab Change Version on Windows and unlocks on POSIX", async () => {
    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: false,
    });

    const { unmount } = renderWithProviders(
      <UpgradesModeTab
        serverId="srv-1"
        server={SAMPLE_SERVER}
        canWrite
        canManageVersioning
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("open-change-version-btn")).toBeDisabled();
    });
    expect(screen.getByTestId("change-version-windows-hint")).toHaveTextContent("v0.1.2");
    unmount();

    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: true,
    });

    renderWithProviders(
      <UpgradesModeTab
        serverId="srv-1"
        server={SAMPLE_SERVER}
        canWrite
        canManageVersioning
      />,
    );

    await waitFor(() => {
      expect(screen.getByTestId("open-change-version-btn")).toBeEnabled();
    });
    expect(screen.queryByTestId("change-version-windows-hint")).not.toBeInTheDocument();
  });

  it("hard-locks SafeUpgradeWizardModal, ModpackInstallWizardModal, and ModpackVersionModal on Windows", async () => {
    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: false,
    });

    const onClose = vi.fn();
    const { unmount } = renderWithProviders(
      <>
        <SafeUpgradeWizardModal
          serverId="srv-1"
          serverName="Fabric One"
          isOpen
          onClose={onClose}
          serverMode="simple"
          serverType="fabric"
          currentMc="1.21.1"
        />
        <ModpackInstallWizardModal
          serverId="srv-1"
          serverName="Fabric One"
          isOpen
          onClose={onClose}
          serverMode="simple"
        />
        <ModpackVersionModal project={SAMPLE_MODPACK} onClose={onClose} />
      </>,
    );

    expect(await screen.findByTestId("safe-upgrade-windows-locked")).toHaveTextContent("v0.1.2");
    expect(await screen.findByTestId("modpack-wizard-windows-locked")).toHaveTextContent("v0.1.2");
    expect(await screen.findByTestId("modpack-version-modal-windows-locked")).toHaveTextContent(
      "v0.1.2",
    );
    expect(screen.queryByTestId("modpack-version-create-server-btn")).not.toBeInTheDocument();
    unmount();
  });

  it("locks Marketplace Modpacks tab on Windows while keeping Plugins and Mods tabs active", async () => {
    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: false,
    });

    const { unmount } = renderWithProviders(<PluginMarketplacePage />, ["/marketplace"]);

    await waitFor(() => {
      expect(screen.getByTestId("marketplace-tab-modpacks")).toBeDisabled();
    });
    expect(screen.getByTestId("marketplace-tab-plugins")).toBeEnabled();
    expect(screen.getByTestId("marketplace-tab-mods")).toBeEnabled();
    expect(screen.getByTestId("marketplace-modpacks-windows-hint")).toHaveTextContent("v0.1.2");
    unmount();

    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: true,
    });

    renderWithProviders(<PluginMarketplacePage />, ["/marketplace"]);
    await waitFor(() => {
      expect(screen.getByTestId("marketplace-tab-modpacks")).toBeEnabled();
    });
    expect(screen.queryByTestId("marketplace-modpacks-windows-hint")).not.toBeInTheDocument();
  });

  it("locks ServerModsPage Install Modpack button on Windows and unlocks on POSIX", async () => {
    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: false,
    });

    const { unmount } = renderWithProviders(<ServerModsPage />);
    // Select srv-1 via Route param wrapper isn't needed when lastUsedServerId matches or we render under route
    unmount();

    const { Route, Routes } = await import("react-router-dom");
    const { unmount: unmount2 } = renderWithProviders(
      <Routes>
        <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
      </Routes>,
      ["/servers/srv-1/mods"],
    );

    await waitFor(() => {
      expect(screen.getByTestId("open-modpack-wizard-btn")).toBeDisabled();
    });
    expect(screen.getByTestId("mods-page-modpack-windows-hint")).toHaveTextContent("v0.1.2");
    unmount2();

    getSetupStatusMock.mockResolvedValue({
      initialized: true,
      access_mode: "LOCAL",
      user_count: 1,
      version: "0.1.1",
      advanced_mode_enabled: true,
    });

    renderWithProviders(
      <Routes>
        <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
      </Routes>,
      ["/servers/srv-1/mods"],
    );

    await waitFor(() => {
      expect(screen.getByTestId("open-modpack-wizard-btn")).toBeEnabled();
    });
    expect(screen.queryByTestId("mods-page-modpack-windows-hint")).not.toBeInTheDocument();
  });
});
