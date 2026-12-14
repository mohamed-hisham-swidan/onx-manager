import { describe, it, expect, vi, beforeEach } from "vitest";
import { render, screen, fireEvent, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { MemoryRouter, Route, Routes } from "react-router-dom";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { UpgradePinnedBanner } from "./UpgradePinnedBanner";
import { ServerShell } from "@/layouts/ServerShell";
import { ServerModsPage } from "@/server_manager/pages/ServerModsPage";
import { ServerDetailPage } from "@/server_manager/pages/ServerDetailPage";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import { useOperationStore } from "@/operations/stores/operationStore";
import { resetOperationPollersForTests } from "@/operations/hooks/useOperationPoller";
import type { ServerDetailResponse, ServerUpgradeResponse } from "@/server_manager/types";
import type { OperationDetail } from "@/operations/types";

const mockApi = vi.hoisted(() => ({
  getMe: vi.fn(),
  getServer: vi.fn(),
  listServers: vi.fn(),
  listServerUpgrades: vi.fn(),
  listOperations: vi.fn(),
  getOperation: vi.fn(),
  getServerBranches: vi.fn(),
  getBranchRuntime: vi.fn(),
  listDataTemplates: vi.fn(),
  getServerHealthStatus: vi.fn(),
  getServerExposure: vi.fn(),
  getServerRuntime: vi.fn(),
  getServerMetrics: vi.fn(),
  getConsoleHistory: vi.fn(),
  listPlugins: vi.fn(),
  uploadPluginOrMod: vi.fn(),
  inspectModpack: vi.fn(),
  getServerP55Settings: vi.fn(),
  startServer: vi.fn(),
  stopServer: vi.fn(),
  restartServer: vi.fn(),
}));

vi.mock("@/services/api", () => ({
  ApiError: class ApiError extends Error {
    status: number;
    code: string;
    detail?: unknown;
    constructor(status: number, code: string, message: string, detail?: unknown) {
      super(message);
      this.status = status;
      this.code = code;
      this.detail = detail;
    }
  },
  createAuthenticatedApi: () => mockApi,
}));

vi.mock("@/hooks/useWebSocket", () => ({
  subscribeChannels: vi.fn(),
  unsubscribeChannels: vi.fn(),
  useWebSocket: () => ({ status: "connected" }),
}));

vi.mock("@/server_manager/components/ServerConsole", () => ({
  ServerConsole: () => <div data-testid="mock-server-console">Console</div>,
}));

const BASE_SERVER: ServerDetailResponse = {
  server_id: "srv-wave4",
  name: "Wave4 SMP",
  status: "stopped",
  server_type: "fabric",
  minecraft_version: "1.21.4",
  port: 25565,
  min_memory_mb: 2048,
  max_memory_mb: 4096,
  max_players: 20,
  mode: "simple",
  provider: "docker",
  created_at: "2026-01-01T00:00:00Z",
  updated_at: "2026-01-01T00:00:00Z",
} as unknown as ServerDetailResponse;

const ADMIN_USER = {
  user_id: "admin-1",
  email: "admin@example.com",
  display_name: "Admin",
  roles: ["admin"],
  permissions: ["*"],
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  last_login_at: null,
  all_servers_access: true,
  assigned_server_ids: [],
  denied_permissions: [],
};

const VIEWER_USER = {
  user_id: "viewer-1",
  email: "viewer@example.com",
  display_name: "Viewer",
  roles: ["viewer"],
  permissions: [],
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  last_login_at: null,
  all_servers_access: true,
  assigned_server_ids: ["srv-wave4"],
  denied_permissions: [],
};

const NO_SETTINGS_USER = {
  user_id: "ops-1",
  email: "ops@example.com",
  display_name: "Ops Without Settings",
  roles: ["server_admin"],
  permissions: [],
  is_active: true,
  created_at: "2026-01-01T00:00:00Z",
  last_login_at: null,
  all_servers_access: true,
  assigned_server_ids: ["srv-wave4"],
  denied_permissions: ["settings"],
};

const UPGRADE_BASE: ServerUpgradeResponse = {
  id: "upg-w4-1",
  server_id: "srv-wave4",
  mode: "simple",
  kind: "version_upgrade",
  status: "staging",
  source_mc: "1.21.1",
  target_mc: "1.21.4",
  source_loader_id: "fabric",
  source_loader_version: "0.16.0",
  target_loader_id: "fabric",
  target_loader_version: "0.16.9",
  upgrade_branch: null,
  pre_upgrade_backup_id: "bkp-1",
  class_c_snapshot_id: "snap-1",
  pinned_until_confirm: false,
  health_gate_passed: null,
  reminder_72h_overdue: false,
  operation_id: null,
  error_code: null,
  error_message: null,
  created_at: "2026-12-06T10:00:00Z",
  updated_at: "2026-12-06T10:05:00Z",
} as unknown as ServerUpgradeResponse;

function makeClient() {
  return new QueryClient({
    defaultOptions: { queries: { retry: false } },
  });
}

function createFileDragEvent(files: File[]) {
  return {
    dataTransfer: {
      types: ["Files"],
      files,
      dropEffect: "copy",
    },
  };
}

describe("Wave 4 — RBAC, Operation Hydration, Server Lock, Full-Area Drop & Console Banners", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    window.localStorage.clear();
    window.sessionStorage.clear();
    resetOperationPollersForTests();
    useOperationStore.getState().reset();

    mockApi.getMe.mockResolvedValue(ADMIN_USER);
    mockApi.getServer.mockResolvedValue(BASE_SERVER);
    mockApi.listServers.mockResolvedValue([BASE_SERVER]);
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-wave4",
      items: [],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.listOperations.mockResolvedValue([]);
    mockApi.getServerBranches.mockResolvedValue([]);
    mockApi.getBranchRuntime.mockResolvedValue(null);
    mockApi.listDataTemplates.mockResolvedValue([]);
    mockApi.getServerHealthStatus.mockResolvedValue({ status: "healthy" });
    mockApi.getServerExposure.mockResolvedValue(null);
    mockApi.getServerRuntime.mockResolvedValue(null);
    mockApi.getServerMetrics.mockResolvedValue([]);
    mockApi.listPlugins.mockResolvedValue([]);
    mockApi.getServerP55Settings.mockResolvedValue({
      server_id: "srv-wave4",
      install_optional_server_files: false,
    });
  });

  describe("UpgradePinnedBanner RBAC (CV-08)", () => {
    it("shows ZERO mutating CTAs to a Viewer on active staging, pinned, and terminal outcome banners", async () => {
      mockApi.getMe.mockResolvedValue(VIEWER_USER);

      // 1. Active staging/testing banner
      mockApi.listServerUpgrades.mockResolvedValueOnce({
        server_id: "srv-wave4",
        items: [],
        active_upgrade: { ...UPGRADE_BASE, status: "testing", targets_main: true },
        banner_active: true,
        reminder_72h_overdue: false,
      });
      const { unmount } = render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter>
            <UpgradePinnedBanner serverId="srv-wave4" />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByTestId("upgrade-pinned-banner")).toBeInTheDocument();
      expect(screen.queryByTestId("banner-apply-live-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("banner-discard-upgrade-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("banner-resume-upgrade-btn")).not.toBeInTheDocument();
      unmount();

      // 2. Pinned confirmation banner
      mockApi.listServerUpgrades.mockResolvedValueOnce({
        server_id: "srv-wave4",
        items: [],
        active_upgrade: {
          ...UPGRADE_BASE,
          status: "active_pinned",
          pinned_until_confirm: true,
        },
        banner_active: true,
        reminder_72h_overdue: false,
      });
      const pinned = render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter>
            <UpgradePinnedBanner serverId="srv-wave4" />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByTestId("upgrade-pinned-banner")).toBeInTheDocument();
      expect(screen.queryByTestId("banner-confirm-upgrade-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("banner-emergency-rollback-btn")).not.toBeInTheDocument();
      pinned.unmount();

      // 3. Rolled-back outcome banner (Dismiss allowed, Try Again hidden)
      mockApi.listServerUpgrades.mockResolvedValueOnce({
        server_id: "srv-wave4",
        items: [{ ...UPGRADE_BASE, id: "upg-rb-1", status: "rolled_back", updated_at: new Date().toISOString() }],
        active_upgrade: null,
        banner_active: false,
        reminder_72h_overdue: false,
      });
      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter>
            <UpgradePinnedBanner serverId="srv-wave4" />
          </MemoryRouter>
        </QueryClientProvider>,
      );
      expect(await screen.findByTestId("upgrade-outcome-banner")).toBeInTheDocument();
      expect(screen.getByTestId("outcome-banner-dismiss-btn")).toBeInTheDocument();
      expect(screen.queryByTestId("outcome-banner-retry-btn")).not.toBeInTheDocument();
    });

    it("hides mutating CTAs when user is missing settings capability", async () => {
      mockApi.getMe.mockResolvedValue(NO_SETTINGS_USER);
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-wave4",
        items: [],
        active_upgrade: {
          ...UPGRADE_BASE,
          status: "active_pinned",
          pinned_until_confirm: true,
        },
        banner_active: true,
        reminder_72h_overdue: false,
      });

      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter>
            <UpgradePinnedBanner serverId="srv-wave4" />
          </MemoryRouter>
        </QueryClientProvider>,
      );

      expect(await screen.findByTestId("upgrade-pinned-banner")).toBeInTheDocument();
      expect(screen.queryByTestId("banner-confirm-upgrade-btn")).not.toBeInTheDocument();
      expect(screen.queryByTestId("banner-emergency-rollback-btn")).not.toBeInTheDocument();
    });
  });

  describe("ServerShell operation hydration & per-server lock", () => {
    it("hydrates active MODPACK_INSTALL from listOperations on mount, locks Start, and opens drawer from header pill", async () => {
      const user = userEvent.setup();
      const runningOp: OperationDetail = {
        id: "op-hydrate-1",
        type: "MODPACK_INSTALL",
        target_type: "server",
        target_id: "srv-wave4",
        actor_id: "admin-1",
        status: "RUNNING",
        idempotency_key: null,
        current_step_id: "DOWNLOAD_MODS",
        last_event_seq: 2,
        failure_code: null,
        error_message: null,
        cancellation_requested: false,
        timeout_seconds: 900,
        created_at: "2026-12-06T12:00:00Z",
        started_at: "2026-12-06T12:00:01Z",
        finished_at: null,
        elapsed_ms: 3000,
        steps: [],
        metadata: {},
      };
      mockApi.listOperations.mockResolvedValue([runningOp]);
      mockApi.getOperation.mockResolvedValue(runningOp);

      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/console"]}>
            <Routes>
              <Route path="/servers/:serverId/*" element={<ServerShell />}>
                <Route path="console" element={<div>Console child</div>} />
              </Route>
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      // Header status pill appears after hydration
      const pill = await screen.findByTestId("server-active-op-pill");
      expect(pill).toHaveTextContent("Installing Modpack…");

      // Start button is locked while operation runs
      const startBtn = screen.getByRole("button", { name: /^Start$/i });
      expect(startBtn).toBeDisabled();

      // Clicking pill opens OperationDetailsModal for that op
      await user.click(pill);
      expect(useOperationStore.getState().activeDetailsId).toBe("op-hydrate-1");
    });
  });

  describe("ServerModsPage FullAreaDropOverlay", () => {
    it("uploads .jar files on drop, opens ModpackInstallWizardModal with initialFile on .mrpack drop, and blocks drops when server is locked", async () => {
      mockApi.uploadPluginOrMod.mockResolvedValue({ plugin_id: "p1", name: "sodium" });
      mockApi.inspectModpack.mockResolvedValue({
        staged_pack_id: "stage-1",
        mc_version: "1.21.4",
        loader_id: "fabric",
        loader_version: "0.16.9",
        has_unresolved_blockers: false,
        plan: {
          source: "modrinth",
          project_id: "pack-1",
          version_id: "v1",
          version_label: "Pack 1.0",
          index_sha256: "abc",
          mc_version: "1.21.4",
          loader_id: "fabric",
          loader_version: "0.16.9",
          files: [],
          overrides: [],
          manual_blockers: [],
          warnings: [],
          skipped_client_files: [],
          skipped_client_override_jars: [],
          skipped_optional_files: [],
          skipped_client_entries: [],
          base_overrides_count: 0,
        },
      });

      const { unmount } = render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/mods"]}>
            <Routes>
              <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const container = await screen.findByTestId("mods-full-area-drop-container");

      // Wait for permissions to resolve
      await waitFor(() => {
        expect(screen.getByTestId("open-modpack-wizard-btn")).not.toBeDisabled();
      });

      // 1. Dropping a .jar triggers mod upload
      const jarFile = new File(["jarbytes"], "sodium.jar", { type: "application/java-archive" });
      fireEvent.drop(container, createFileDragEvent([jarFile]));
      await waitFor(() => {
        expect(mockApi.uploadPluginOrMod).toHaveBeenCalledWith("srv-wave4", jarFile, undefined);
      });

      // 2. Dropping a .mrpack opens ModpackInstallWizardModal and auto-triggers inspectModpack
      const mrpackFile = new File(["zipbytes"], "coolpack.mrpack", { type: "application/zip" });
      fireEvent.drop(container, createFileDragEvent([mrpackFile]));
      await waitFor(() => {
        expect(screen.getByTestId("modpack-install-modal")).toBeInTheDocument();
        expect(mockApi.inspectModpack).toHaveBeenCalledWith(
          "srv-wave4",
          mrpackFile,
          expect.objectContaining({ format: "auto" }),
        );
      });

      unmount();

      // 3. When server is locked by an active operation, drops are ignored
      vi.clearAllMocks();
      mockApi.getMe.mockResolvedValue(ADMIN_USER);
      mockApi.listServers.mockResolvedValue([BASE_SERVER]);
      mockApi.listPlugins.mockResolvedValue([]);
      useOperationStore.getState().setOperation({
        id: "op-lock-1",
        type: "SERVER_UPGRADE",
        target_type: "server",
        target_id: "srv-wave4",
        actor_id: "admin-1",
        status: "RUNNING",
        idempotency_key: null,
        current_step_id: "STAGE_FILES",
        last_event_seq: 1,
        failure_code: null,
        error_message: null,
        cancellation_requested: false,
        timeout_seconds: 900,
        created_at: "2026-12-06T12:00:00Z",
        started_at: "2026-12-06T12:00:01Z",
        finished_at: null,
        elapsed_ms: 1000,
        steps: [],
        metadata: {},
      });

      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/mods"]}>
            <Routes>
              <Route path="/servers/:serverId/mods" element={<ServerModsPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const lockedContainer = await screen.findByTestId("mods-full-area-drop-container");
      fireEvent.drop(lockedContainer, createFileDragEvent([jarFile]));
      expect(mockApi.uploadPluginOrMod).not.toHaveBeenCalled();
      expect(screen.getByTestId("open-modpack-wizard-btn")).toBeDisabled();
    });
  });

  describe("ServerDetailPage incomplete-install banner & branch runtime status", () => {
    it("renders dismissible incomplete-install banner on failed modpack op and persists dismissal per op ID", async () => {
      const user = userEvent.setup();
      mockApi.listOperations.mockResolvedValue([
        {
          id: "op-failed-mp-1",
          type: "MODPACK_INSTALL",
          target_type: "server",
          target_id: "srv-wave4",
          status: "FAILED",
          current_step_id: "APPLY_AND_COMMIT",
          last_event_seq: 5,
          failure_code: "IO_ERROR",
          error_message: "Disk full",
          created_at: "2026-12-06T12:00:00Z",
          started_at: "2026-12-06T12:00:01Z",
          finished_at: "2026-12-06T12:00:10Z",
          elapsed_ms: 9000,
        },
      ]);

      const { unmount } = render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/console"]}>
            <Routes>
              <Route path="/servers/:serverId/console" element={<ServerDetailPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      const banner = await screen.findByTestId("incomplete-install-banner");
      expect(banner).toHaveTextContent(
        "Last modpack install didn't finish — some files may be incomplete.",
      );

      await user.click(screen.getByTestId("dismiss-incomplete-install-btn"));
      expect(screen.queryByTestId("incomplete-install-banner")).not.toBeInTheDocument();
      unmount();

      // Re-mount: stays dismissed because op-failed-mp-1 is persisted in localStorage
      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/console"]}>
            <Routes>
              <Route path="/servers/:serverId/console" element={<ServerDetailPage />} />
            </Routes>
          </MemoryRouter>
        </QueryClientProvider>,
      );
      await screen.findByTestId("mock-server-console");
      expect(screen.queryByTestId("incomplete-install-banner")).not.toBeInTheDocument();
    });

    it("renders the console for a crashed branch with strip ports and an enabled destroy action", async () => {
      mockApi.getBranchRuntime.mockResolvedValue({
        container_provisioned: true,
        runtime_status: "crashed",
        port_set: {
          game_port: 25600,
          rcon_port: 25601,
          query_port: null,
        },
      });

      render(
        <QueryClientProvider client={makeClient()}>
          <MemoryRouter initialEntries={["/servers/srv-wave4/console?branch=exp-1"]}>
            <ServerBranchContext.Provider
              value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
                branch: "exp-1",
                setBranch: vi.fn(),
                gitBacked: true,
                serverMode: "advanced",
              }}
            >
              <Routes>
                <Route path="/servers/:serverId/console" element={<ServerDetailPage />} />
              </Routes>
            </ServerBranchContext.Provider>
          </MemoryRouter>
        </QueryClientProvider>,
      );

      expect(await screen.findByTestId("mock-server-console")).toBeInTheDocument();
      expect(screen.queryByTestId("branch-console-lifecycle-card")).not.toBeInTheDocument();
      expect(screen.queryByTestId("branch-container-unprovisioned-state")).not.toBeInTheDocument();
      const strip = screen.getByTestId("console-live-facts-strip");
      expect(strip).toHaveTextContent("Fresh World");
      const ports = await screen.findByTestId("branch-console-ports");
      expect(ports).toHaveTextContent("Game 25600");
      expect(ports.textContent).not.toContain("Query");
      expect(screen.getByTestId("branch-console-destroy-btn")).toBeEnabled();
    });
  });
});
