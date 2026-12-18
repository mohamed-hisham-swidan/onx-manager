import React from "react";
import { describe, it, expect, vi, beforeEach } from "vitest";
import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import userEvent from "@testing-library/user-event";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { MemoryRouter } from "react-router-dom";
import { useOperationStore } from "@/operations/stores/operationStore";
import { resetOperationPollersForTests } from "@/operations/hooks/useOperationPoller";
import { ServerBranchContext } from "@/server_manager/context/ServerBranchContext";
import type {
  CompatibilityMatrixPayload,
  ManualDownloadBlockerItem,
  ModpackInspectResponse,
  ServerUpgradeResponse,
} from "@/server_manager/types";
import { ModpackInstallWizardModal } from "./ModpackInstallWizardModal";
import { SafeUpgradeWizardModal } from "./SafeUpgradeWizardModal";
import { ManualBlockerUploadList } from "./ManualBlockerUploadList";

const mockApi = vi.hoisted(() => ({
  getServer: vi.fn(),
  stopServer: vi.fn(),
  startServer: vi.fn(),
  startBranchRun: vi.fn(),
  getServerP55Settings: vi.fn(),
  inspectModpack: vi.fn(),
  installModpack: vi.fn(),
  searchMarketplaceGlobal: vi.fn(),
  getMarketplaceProjectVersions: vi.fn(),
  resolveUpgradeManualUpload: vi.fn(),
  listServerUpgrades: vi.fn(),
  getServerUpgrade: vi.fn(),
  planServerUpgrade: vi.fn(),
  prepareServerUpgradeTest: vi.fn(),
  applyServerUpgrade: vi.fn(),
  confirmServerUpgrade: vi.fn(),
  rollbackServerUpgrade: vi.fn(),
  getOperation: vi.fn(),
  cancelOperation: vi.fn(),
  listOperations: vi.fn(),
  listSoftwareVersions: vi.fn(),
  getServerExposure: vi.fn(),
  getServerBranches: vi.fn(),
}));

vi.mock("@/services/api", async () => {
  const actual =
    await vi.importActual<typeof import("@/services/api")>("@/services/api");
  return {
    ...actual,
    createAuthenticatedApi: () => mockApi,
  };
});

function createFileDragEvent(files: File[]) {
  return {
    dataTransfer: {
      files,
      types: ["Files"],
      dropEffect: "copy",
    },
  };
}

function renderWithProviders(
  ui: React.ReactElement,
  qc?: QueryClient,
) {
  const queryClient =
    qc ?? new QueryClient({ defaultOptions: { queries: { retry: false } } });
  return {
    queryClient,
    ...render(
      <QueryClientProvider client={queryClient}>
        <MemoryRouter>{ui}</MemoryRouter>
      </QueryClientProvider>,
    ),
  };
}

const SAMPLE_INSPECTION: ModpackInspectResponse = {
  server_id: "srv-w5",
  staged_pack_id: "staged-w5-1",
  source: "modrinth",
  mc_version: "1.21.4",
  loader_id: "fabric",
  loader_version: "0.16.10",
  has_unresolved_blockers: false,
  plan: {
    source: "modrinth",
    project_id: "proj-w5",
    version_id: "ver-w5",
    version_label: "Wave5 Pack 2.0",
    index_sha256: "abc123",
    mc_version: "1.21.4",
    loader_id: "fabric",
    loader_version: "0.16.10",
    files: [
      {
        path: "mods/lithium.jar",
        sha1: "sha1a",
        sha512: "sha512a",
        sha256: null,
        size: 1048576,
        downloads: ["https://cdn.modrinth.com/lithium.jar"],
        env_server: "required",
        optional: false,
        origin: "modrinth",
        project_id: "p1",
        version_id: "v1",
        source_layer: "modpack",
        curseforge_project_id: null,
        curseforge_file_id: null,
      },
      {
        path: "mods/ferritecore.jar",
        sha1: "sha1b",
        sha512: "sha512b",
        sha256: null,
        size: 524288,
        downloads: ["https://cdn.modrinth.com/ferritecore.jar"],
        env_server: "required",
        optional: false,
        origin: "modrinth",
        project_id: "p2",
        version_id: "v2",
        source_layer: "modpack",
        curseforge_project_id: null,
        curseforge_file_id: null,
      },
    ],
    overrides: [
      {
        path: "config/lithium.properties",
        archive_path: "overrides/config/lithium.properties",
        source_layer: "modpack",
        classification: "config",
        sha256: "s256",
        sha512: "s512",
        sha1: "s1",
        size: 128,
      },
    ],
    manual_blockers: [],
    skipped_client_files: ["mods/iris.jar"],
    skipped_optional_files: [],
    skipped_client_override_jars: [],
    discarded_paths: [],
    warnings: [],
  },
};

const MATRIX_WITH_MIX: CompatibilityMatrixPayload = {
  source_mc: "1.21.1",
  target_mc: "1.21.4",
  source_loader: { id: "fabric", version: "0.16.9" },
  target_loader: { id: "fabric", version: "0.16.10" },
  entries: [
    {
      path: "mods/lithium.jar",
      status: "carried",
      origin: "modrinth",
      source_sha256: "a",
      source_sha512: null,
      source_project_id: "p1",
      source_version_id: "v1",
      target_sha256: "b",
      target_sha512: null,
      target_sha1: null,
      target_size: 1000,
      target_project_id: "p1",
      target_version_id: "v2",
      target_version_number: "2.0.0",
      download_url: "https://cdn.modrinth.com/lithium.jar",
      required_by: [],
      detail: "Updates to 2.0.0",
      manual_blocker: null,
      excluded_by_operator: false,
      is_blocker: false,
    },
    {
      path: "mods/custom-addon.jar",
      status: "warning: unresolved_carried",
      origin: "manual",
      source_sha256: "c",
      source_sha512: null,
      source_project_id: null,
      source_version_id: null,
      target_sha256: null,
      target_sha512: null,
      target_sha1: null,
      target_size: null,
      target_project_id: null,
      target_version_id: null,
      target_version_number: null,
      download_url: null,
      required_by: [],
      detail: "Untracked custom mod",
      manual_blocker: null,
      excluded_by_operator: false,
      is_blocker: false,
    },
    {
      path: "mods/broken-mod.jar",
      status: "blocker: no_target_build",
      origin: "modrinth",
      source_sha256: "d",
      source_sha512: null,
      source_project_id: "p3",
      source_version_id: "v3",
      target_sha256: null,
      target_sha512: null,
      target_sha1: null,
      target_size: null,
      target_project_id: null,
      target_version_id: null,
      target_version_number: null,
      download_url: null,
      required_by: [],
      detail: "No build for 1.21.4",
      manual_blocker: null,
      excluded_by_operator: false,
      is_blocker: true,
    },
  ],
  bfs_depth_reached: 2,
  bfs_projects_resolved: 3,
  excluded_paths: [],
  kept_paths: [],
  has_blockers: true,
  blockers_count: 1,
  warnings_count: 1,
};

const UPGRADE_BASE: ServerUpgradeResponse = {
  id: "upg-w5-1",
  server_id: "srv-w5",
  kind: "upgrade",
  mode: "simple",
  status: "planned",
  source_mc: "1.21.1",
  target_mc: "1.21.4",
  source_loader_id: "fabric",
  source_loader_version: "0.16.9",
  target_loader_id: "fabric",
  target_loader_version: "0.16.10",
  target_lec_key: null,
  upgrade_branch: null,
  source_branch: "main",
  in_place: false,
  targets_main: true,
  operation_id: null,
  journal_id: null,
  previous_main_sha: null,
  target_main_sha: null,
  pre_upgrade_backup_id: "bak-1",
  class_c_snapshot_id: null,
  data_template_id: null,
  plan: null,
  matrix: { ...MATRIX_WITH_MIX, entries: [MATRIX_WITH_MIX.entries[0]], has_blockers: false, blockers_count: 0, warnings_count: 0 },
  merge_conflicts: [],
  manual_blockers: null,
  pinned_until_confirm: false,
  health_gate_passed: null,
  reminder_72h_overdue: false,
  error_code: null,
  error_message: null,
  confirmed_at: null,
  rolled_back_at: null,
  created_at: "2026-12-06T00:00:00Z",
  updated_at: "2026-12-06T00:00:00Z",
};

describe("Wave 5 — Unified Centered Modal Wizards", () => {
  beforeEach(() => {
    vi.clearAllMocks();
    resetOperationPollersForTests();
    useOperationStore.getState().reset();
    window.localStorage.clear();
    window.sessionStorage.clear();
    mockApi.getServer.mockResolvedValue({
      server_id: "srv-w5",
      status: "stopped",
      mode: "simple",
    });
    mockApi.getServerP55Settings.mockResolvedValue(null);
    mockApi.listServerUpgrades.mockResolvedValue({
      server_id: "srv-w5",
      items: [],
      active_upgrade: null,
      banner_active: false,
      reminder_72h_overdue: false,
    });
    mockApi.listSoftwareVersions.mockResolvedValue(["1.21.4", "1.21.1"]);
    mockApi.getServerExposure.mockResolvedValue(null);
    mockApi.getServerBranches.mockResolvedValue([]);
  });

  describe("ModpackInstallWizardModal (Wave 5)", () => {
    it("shows upload progress and submits exclusions and timeout for the inspected branch", async () => {
      const user = userEvent.setup();
      let resolveInspect!: (val: ModpackInspectResponse) => void;
      mockApi.inspectModpack.mockImplementation(
        (
          _serverId: string,
          _file: File,
          opts?: { onUploadProgress?: (pct: number) => void; branch?: string },
        ) =>
          new Promise<ModpackInspectResponse>((res) => {
            opts?.onUploadProgress?.(42);
            resolveInspect = res;
          }),
      );
      mockApi.installModpack.mockResolvedValue({
        server_id: "srv-w5",
        upgrade_id: "upg-mp-1",
        status: "confirmed",
        mc_version: "1.21.4",
        loader_id: "fabric",
        loader_version: "0.16.10",
        lec_key: null,
        files_installed: 1,
        base_overrides_count: 1,
        commit_sha: "sha-branch-123",
        operation_id: null,
      });

      const { queryClient } = renderWithProviders(
        <ServerBranchContext.Provider
          value={{ selectedDataTemplateId: "", setSelectedDataTemplateId: vi.fn(),
            branch: "modpack-test",
            setBranch: vi.fn(),
            gitBacked: true,
            serverMode: "advanced",
          }}
        >
          <ModpackInstallWizardModal
            serverId="srv-w5"
            branch="modpack-test"
            serverMode="advanced"
            isOpen
            onClose={vi.fn()}
          />
        </ServerBranchContext.Provider>,
      );
      const invalidateSpy = vi.spyOn(queryClient, "invalidateQueries");

      expect(screen.getByRole("dialog")).toBeInTheDocument();

      // Drop a .mrpack file on Step 1 -> starts XHR upload immediately with upload % & branch
      const dropzone = screen.getByTestId("modpack-step1-dropzone");
      const mrpack = new File(["pack"], "wave5.mrpack", {
        type: "application/zip",
      });
      fireEvent.drop(dropzone, createFileDragEvent([mrpack]));

      expect(await screen.findByTestId("modpack-upload-progress")).toHaveTextContent(
        "Uploading 42%",
      );
      expect(mockApi.inspectModpack).toHaveBeenCalledWith(
        "srv-w5",
        mrpack,
        expect.objectContaining({
          branch: "modpack-test",
          onUploadProgress: expect.any(Function),
        }),
      );

      resolveInspect(SAMPLE_INSPECTION);

      // Step 2: 3-stat strip + NO background checkbox
      expect(await screen.findByTestId("modpack-stat-strip")).toHaveTextContent(
        "Server mods",
      );
      expect(
        screen.queryByTestId("modpack-async-checkbox"),
      ).not.toBeInTheDocument();

      // Open collapsed Advanced Options: pick 30m timeout + exclude ferritecore.jar
      await user.click(screen.getByTestId("modpack-advanced-options-toggle"));
      await user.click(screen.getByTestId("timeout-preset-30m"));
      await user.click(
        screen.getByTestId("modpack-include-mod-mods/ferritecore.jar"),
      );

      await user.click(screen.getByTestId("confirm-install-modpack-btn"));

      await waitFor(() =>
        expect(mockApi.installModpack).toHaveBeenCalledWith("srv-w5", {
          staged_pack_id: "staged-w5-1",
          branch: "modpack-test",
          build_lec: false,
          async_mode: true,
          excluded_paths: ["mods/ferritecore.jar"],
          timeout_seconds: 1800,
        }),
      );

      // Step 4: "Modpack installed" + mode-aware Advanced CTAs + query invalidation
      expect(await screen.findByText("Modpack installed")).toBeInTheDocument();
      expect(screen.getByTestId("modpack-done-start-btn")).toHaveTextContent(
        "Start Branch Test",
      );
      expect(screen.getByTestId("modpack-done-git-btn")).toBeInTheDocument();
      expect(invalidateSpy).toHaveBeenCalled();
    });

    it("requires confirmation and waits for the server stop before installing", async () => {
      const user = userEvent.setup();
      mockApi.inspectModpack.mockResolvedValue(SAMPLE_INSPECTION);
      let finishStop!: () => void;
      mockApi.stopServer.mockImplementation(
        () => new Promise((resolve) => {
          finishStop = () => resolve({ status: "stopped" });
        }),
      );
      mockApi.installModpack.mockResolvedValue({
        server_id: "srv-w5",
        upgrade_id: "upg-mp-2",
        status: "confirmed",
        mc_version: "1.21.4",
        loader_id: "fabric",
        loader_version: "0.16.10",
        lec_key: null,
        files_installed: 2,
        base_overrides_count: 1,
        commit_sha: null,
        operation_id: null,
      });

      renderWithProviders(
        <ModpackInstallWizardModal
          serverId="srv-w5"
          serverMode="simple"
          serverStatus="running"
          initialFile={new File(["pack"], "run.mrpack", { type: "application/zip" })}
          isOpen
          onClose={vi.fn()}
        />,
      );

      const primaryBtn = await screen.findByTestId("confirm-install-modpack-btn");
      expect(primaryBtn).toHaveTextContent("Stop & Install");

      // First click arms "Sure?" without calling stopServer or installModpack
      await user.click(primaryBtn);
      expect(primaryBtn).toHaveTextContent("Sure?");
      expect(mockApi.stopServer).not.toHaveBeenCalled();
      expect(mockApi.installModpack).not.toHaveBeenCalled();

      // Escape resets back to "Stop & Install"
      fireEvent.keyDown(window, { key: "Escape" });
      expect(primaryBtn).toHaveTextContent("Stop & Install");

      // Click twice to confirm -> stops server then launches async install
      await user.click(primaryBtn);
      expect(primaryBtn).toHaveTextContent("Sure?");
      await user.click(primaryBtn);

      expect(mockApi.stopServer).toHaveBeenCalledWith("srv-w5");
      expect(mockApi.installModpack).not.toHaveBeenCalled();
      finishStop();
      expect(await screen.findByText("Modpack installed")).toBeInTheDocument();
      expect(mockApi.installModpack).toHaveBeenCalledWith(
        "srv-w5",
        expect.objectContaining({ async_mode: true }),
      );
      expect(screen.getByTestId("modpack-done-start-btn")).toHaveTextContent(
        "Start Server",
      );
    });

    it("renders 6-step OperationStepper, Cancel, Minimize to Background, and preserves failure logs with Retry", async () => {
      const user = userEvent.setup();
      const onClose = vi.fn();
      mockApi.inspectModpack.mockResolvedValue(SAMPLE_INSPECTION);
      mockApi.installModpack.mockResolvedValue({
        server_id: "srv-w5",
        upgrade_id: "upg-mp-3",
        status: "installing",
        mc_version: "1.21.4",
        loader_id: "fabric",
        loader_version: "0.16.10",
        lec_key: null,
        files_installed: 0,
        base_overrides_count: 0,
        commit_sha: null,
        operation_id: "op-mp-fail-1",
      });
      mockApi.getOperation.mockResolvedValue({
        id: "op-mp-fail-1",
        type: "MODPACK_INSTALL",
        target_type: "server",
        target_id: "srv-w5",
        actor_id: "admin",
        status: "FAILED",
        idempotency_key: null,
        current_step_id: "DOWNLOAD_MODS",
        last_event_seq: 3,
        failure_code: "DOWNLOAD_ERROR",
        error_message: "Upstream CDN timed out",
        cancellation_requested: false,
        timeout_seconds: 900,
        created_at: "2026-12-06T00:00:00Z",
        started_at: "2026-12-06T00:00:01Z",
        finished_at: "2026-12-06T00:00:05Z",
        elapsed_ms: 4000,
        steps: [
          {
            id: "s1",
            step_id: "PREPARE_PLAN",
            sequence: 0,
            status: "COMPLETED",
            progress: 1,
            elapsed_ms: 500,
            message_key: null,
            safe_to_retry: true,
            context: {},
            started_at: null,
            completed_at: null,
          },
          {
            id: "s2",
            step_id: "DOWNLOAD_MODS",
            sequence: 1,
            status: "FAILED",
            progress: 0.4,
            elapsed_ms: 3500,
            message_key: null,
            safe_to_retry: true,
            context: { completed_files: 1, total_files: 2 },
            started_at: null,
            completed_at: null,
          },
        ],
        metadata: { logs: ["[info] Downloading mods/lithium.jar", "[error] CDN 504"] },
      });

      renderWithProviders(
        <ModpackInstallWizardModal
          serverId="srv-w5"
          initialFile={new File(["pack"], "fail.mrpack", { type: "application/zip" })}
          isOpen
          onClose={onClose}
        />,
      );

      await user.click(await screen.findByTestId("confirm-install-modpack-btn"));

      // Failure retains Step 3, error diagnostic, Activity Log, and Retry button
      expect(await screen.findByText("Upstream CDN timed out")).toBeInTheDocument();
      expect(screen.getByTestId("modpack-live-logs")).toHaveTextContent("CDN 504");
      expect(screen.getByTestId("retry-modpack-install-btn")).toBeEnabled();
      expect(screen.getByTestId("back-to-review-btn")).toBeEnabled();
    });
    it("shows both Modrinth Marketplace and Local File source tabs and inspects a picked Modrinth modpack version", async () => {
      const user = userEvent.setup();
      mockApi.searchMarketplaceGlobal.mockResolvedValue({
        items: [
          {
            project_id: "proj-fo",
            slug: "fabulously-optimized",
            title: "Fabulously Optimized",
            description: "Fast Fabric pack",
            author: "robotkoer",
            project_types: ["modpack"],
            downloads: 500000,
            follows: 9000,
            icon_url: "",
            latest_version_id: "ver-fo-1",
            categories: ["fabric"],
            loaders: ["fabric"],
          },
        ],
        total_hits: 1,
        offset: 0,
        limit: 12,
      });
      mockApi.getMarketplaceProjectVersions.mockResolvedValue({
        project_id: "proj-fo",
        versions: [
          {
            version_id: "ver-fo-1",
            project_id: "proj-fo",
            name: "5.11.0",
            version_number: "5.11.0",
            game_versions: ["1.21.1"],
            loaders: ["fabric"],
            files: [
              {
                url: "https://cdn.modrinth.com/fo.mrpack",
                filename: "fo-5.11.0.mrpack",
                size_bytes: 120000,
                sha1: "a",
                sha512: "b",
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
        total: 1,
      });
      mockApi.inspectModpack.mockResolvedValue(SAMPLE_INSPECTION);

      renderWithProviders(
        <ModpackInstallWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverStatus="stopped"
        />,
      );

      expect(screen.getByTestId("modpack-source-tab-modrinth")).toBeInTheDocument();
      expect(screen.getByTestId("modpack-source-tab-file")).toBeInTheDocument();

      await user.click(screen.getByTestId("modpack-source-tab-modrinth"));
      await user.click(await screen.findByTestId("modpack-card-proj-fo"));
      await user.click(await screen.findByTestId("modpack-version-row-ver-fo-1"));

      await waitFor(() =>
        expect(mockApi.inspectModpack).toHaveBeenCalledWith(
          "srv-w5",
          { modrinthVersionId: "ver-fo-1", modrinthProjectId: "proj-fo" },
          expect.objectContaining({ install_optional_server_files: false }),
        ),
      );
      expect(await screen.findByTestId("modpack-summary-header")).toBeInTheDocument();
    });

    it("auto-inspects when opened with initialModrinthVersion and lands directly on Step 2", async () => {
      mockApi.inspectModpack.mockResolvedValue(SAMPLE_INSPECTION);

      renderWithProviders(
        <ModpackInstallWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverStatus="stopped"
          initialModrinthVersion={{
            projectId: "proj-fo",
            versionId: "ver-fo-1",
            title: "Fabulously Optimized",
            versionNumber: "5.11.0",
          }}
        />,
      );

      await waitFor(() =>
        expect(mockApi.inspectModpack).toHaveBeenCalledWith(
          "srv-w5",
          { modrinthVersionId: "ver-fo-1", modrinthProjectId: "proj-fo" },
          expect.any(Object),
        ),
      );
      expect(await screen.findByTestId("modpack-summary-header")).toBeInTheDocument();
    });
  });

  describe("SafeUpgradeWizardModal (Wave 5)", () => {
    it("renders human-readable loaders, hoists blockers first with filter chips, and honors run_health_gate=false + timeout_seconds in Simple Mode", async () => {
      const user = userEvent.setup();
      mockApi.planServerUpgrade
        .mockResolvedValueOnce({ ...UPGRADE_BASE, matrix: MATRIX_WITH_MIX, status: "blocked" })
        .mockResolvedValueOnce({ ...UPGRADE_BASE, status: "planned" });
      mockApi.applyServerUpgrade.mockResolvedValue({
        ...UPGRADE_BASE,
        status: "confirmed",
        health_gate_passed: null,
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="neoforge"
          currentMc="1.21.1"
        />,
      );

      expect(screen.getByRole("dialog")).toBeInTheDocument();
      expect(screen.getByTestId("change-version-modal")).toBeInTheDocument();
      const loaderSelect = screen.getByLabelText("Target Loader") as HTMLSelectElement;
      expect(loaderSelect.options[loaderSelect.selectedIndex].text).toBe("NeoForge");

      await user.click(screen.getByTestId("plan-upgrade-btn"));
      await screen.findByTestId("upgrade-compatibility-matrix");

      // Zero raw BFS jargon
      expect(screen.queryByText(/Dependency Depth/i)).not.toBeInTheDocument();
      expect(screen.queryByText(/Projects Resolved/i)).not.toBeInTheDocument();

      // Blockers hoisted to top
      const rows = screen.getAllByTestId(/^matrix-row-/);
      expect(rows[0]).toHaveAttribute("data-testid", "matrix-row-mods/broken-mod.jar");

      // Filter chips work
      await user.click(screen.getByTestId("matrix-filter-blockers"));
      expect(screen.getAllByTestId(/^matrix-row-/)).toHaveLength(1);
      await user.click(screen.getByTestId("matrix-filter-updates"));
      expect(screen.getAllByTestId(/^matrix-row-/)).toHaveLength(1);
      expect(screen.getByTestId("matrix-row-mods/lithium.jar")).toBeInTheDocument();
      await user.click(screen.getByTestId("matrix-filter-custom"));
      expect(screen.getByTestId("matrix-row-mods/custom-addon.jar")).toBeInTheDocument();
      await user.click(screen.getByTestId("matrix-filter-all"));

      // Exclude blocker and configure Advanced Options (timeout + Test Boot off)
      await user.click(screen.getByTestId("exclude-entry-mods/broken-mod.jar"));
      await user.click(screen.getByTestId("upgrade-step2-advanced-options-toggle"));
      await user.click(screen.getByTestId("timeout-preset-30m"));
      await user.click(screen.getByTestId("upgrade-run-health-gate-toggle"));

      await user.click(screen.getByTestId("continue-upgrade-btn"));
      expect(screen.queryByTestId("upgrade-async-checkbox")).not.toBeInTheDocument();

      await user.click(screen.getByTestId("apply-upgrade-live-btn"));

      await waitFor(() =>
        expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith("srv-w5", "upg-w5-1", {
          resolved_conflicts: {},
          async_mode: true,
          run_health_gate: false,
          timeout_seconds: 1800,
        }),
      );

      // Step 4 dedicated Completion Card (never drops back to Step 3!)
      expect(await screen.findByTestId("upgrade-complete-card")).toBeInTheDocument();
      expect(screen.getByText("Version updated")).toBeInTheDocument();
      expect(screen.getByTestId("upgrade-done-console-btn")).toBeInTheDocument();
    });

    it("renders interactive Merge Conflict Picker with Keep Current / Use Incoming buttons and no manual path typing", async () => {
      const user = userEvent.setup();
      const conflictRun: ServerUpgradeResponse = {
        ...UPGRADE_BASE,
        status: "needs_resolution",
        merge_conflicts: [
          {
            path: "config/lithium.properties",
            key_path: "mixin.ai",
            reason: "Both modified",
            ours: "mixin.ai=false",
            theirs: "mixin.ai=true",
          },
          {
            path: "config/paper.yml",
            ours: "max-players: 20",
            theirs: "max-players: 50",
          },
        ],
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [conflictRun],
        active_upgrade: conflictRun,
        banner_active: false,
        reminder_72h_overdue: false,
      });
      mockApi.applyServerUpgrade.mockResolvedValue({
        ...UPGRADE_BASE,
        status: "confirmed",
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="fabric"
          currentMc="1.21.1"
        />,
      );

      expect(await screen.findByTestId("upgrade-conflict-picker")).toBeInTheDocument();
      expect(screen.queryByLabelText("Conflict File Path")).not.toBeInTheDocument();
      // Apply disabled until all conflicts resolved
      expect(screen.getByTestId("apply-upgrade-live-btn")).toBeDisabled();

      await user.click(screen.getByTestId("conflict-keep-current-config/lithium.properties"));
      await user.click(screen.getByTestId("conflict-use-incoming-config/paper.yml"));

      expect(screen.getByTestId("apply-upgrade-live-btn")).toBeEnabled();
      await user.click(screen.getByTestId("apply-upgrade-live-btn"));

      await waitFor(() =>
        expect(mockApi.applyServerUpgrade).toHaveBeenCalledWith(
          "srv-w5",
          "upg-w5-1",
          expect.objectContaining({
            resolved_conflicts: {
              "config/lithium.properties": "mixin.ai=false",
              "config/paper.yml": "max-players: 50",
            },
            async_mode: true,
          }),
        ),
      );
    });

    it("transitions cleanly from active_pinned to confirmed card on Confirm & Keep and to Version rolled back on Rollback", async () => {
      const user = userEvent.setup();
      const pinnedRun: ServerUpgradeResponse = {
        ...UPGRADE_BASE,
        status: "active_pinned",
        pinned_until_confirm: true,
        health_gate_passed: true,
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [pinnedRun],
        active_upgrade: pinnedRun,
        banner_active: true,
        reminder_72h_overdue: false,
      });
      mockApi.confirmServerUpgrade.mockResolvedValue({
        ...pinnedRun,
        status: "confirmed",
        pinned_until_confirm: false,
      });

      const first = renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="fabric"
          currentMc="1.21.1"
        />,
      );

      await user.click(await screen.findByTestId("confirm-upgrade-unpin-btn"));
      expect(await screen.findByTestId("upgrade-complete-card")).toBeInTheDocument();
      expect(screen.getByText("Version updated")).toBeInTheDocument();
      expect(
        screen.queryByTestId("apply-upgrade-live-btn"),
      ).not.toBeInTheDocument();
      first.unmount();

      // Now test Rollback transition (never stays stuck on "Test Boot Passed")
      mockApi.rollbackServerUpgrade.mockResolvedValue({
        ...pinnedRun,
        status: "rolled_back",
        pinned_until_confirm: false,
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="fabric"
          currentMc="1.21.1"
        />,
      );

      const rbBtn = await screen.findByTestId("wizard-rollback-pinned-btn");
      await user.click(rbBtn);
      expect(rbBtn).toHaveTextContent("Confirm Rollback?");
      await user.click(rbBtn);

      await waitFor(() =>
        expect(mockApi.rollbackServerUpgrade).toHaveBeenCalledWith(
          "srv-w5",
          "upg-w5-1",
          expect.objectContaining({ async_mode: true }),
        ),
      );
      expect(await screen.findByText("Version rolled back")).toBeInTheDocument();
      expect(
        screen.queryByText(/Test Boot Passed/i),
      ).not.toBeInTheDocument();
    });

    it("filters synthetic uninstalled #optional: dependency notices out of matrix rows, counts, and action buttons", async () => {
      const baseMatrixEntry = {
        origin: "modrinth",
        source_sha256: null,
        source_sha512: null,
        source_project_id: null,
        source_version_id: null,
        target_sha256: null,
        target_sha512: null,
        target_sha1: null,
        target_size: null,
        target_project_id: null,
        target_version_id: null,
        target_version_number: null,
        download_url: null,
        required_by: [] as string[],
        detail: "",
        manual_blocker: null,
        excluded_by_operator: false,
        is_blocker: false,
      };
      const plannedRun: ServerUpgradeResponse = {
        ...UPGRADE_BASE,
        status: "planned",
        source_loader_id: "paper",
        target_loader_id: "paper",
        matrix: {
          ...UPGRADE_BASE.matrix!,
          source_mc: "1.21.1",
          target_mc: "1.21.4",
          source_loader: { id: "paper", version: "1.21.1" },
          target_loader: { id: "paper", version: "1.21.4" },
          has_blockers: false,
          blockers_count: 0,
          warnings_count: 2,
          kept_paths: [],
          excluded_paths: [],
          entries: [
            {
              ...baseMatrixEntry,
              path: "plugins/ViaVersion-5.12.3.jar#optional:NpvuJQoq",
              status: "warning",
              target_project_id: "NpvuJQoq",
              detail: "Optional dependency NpvuJQoq is not installed",
              required_by: ["plugins/ViaVersion-5.12.3.jar"],
            },
            {
              ...baseMatrixEntry,
              path: "plugins/ViaVersion-5.12.3.jar#optional:TbHIxhx5",
              status: "warning",
              target_project_id: "TbHIxhx5",
              detail: "Optional dependency TbHIxhx5 is not installed",
              required_by: ["plugins/ViaVersion-5.12.3.jar"],
            },
            {
              ...baseMatrixEntry,
              path: "plugins/ViaVersion-5.12.3.jar",
              status: "carried",
              source_version_id: "v1",
              target_version_id: "v2",
              target_project_id: "viaversion",
              detail: "Updated for 1.21.4",
            },
          ],
        },
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [plannedRun],
        active_upgrade: plannedRun,
        banner_active: false,
        reminder_72h_overdue: false,
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="paper"
          currentMc="1.21.1"
        />,
      );

      expect(
        await screen.findByTestId("matrix-row-plugins/ViaVersion-5.12.3.jar"),
      ).toBeInTheDocument();
      expect(
        screen.queryByTestId("matrix-row-plugins/ViaVersion-5.12.3.jar#optional:NpvuJQoq"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("matrix-row-plugins/ViaVersion-5.12.3.jar#optional:TbHIxhx5"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("auto-entry-plugins/ViaVersion-5.12.3.jar#optional:NpvuJQoq"),
      ).not.toBeInTheDocument();
      expect(
        screen.queryByTestId("keep-entry-plugins/ViaVersion-5.12.3.jar#optional:NpvuJQoq"),
      ).not.toBeInTheDocument();
      expect(screen.getByTestId("matrix-filter-all")).toHaveTextContent("All (1)");
      expect(screen.getByTestId("matrix-filter-updates")).toHaveTextContent("Updates (1)");
      expect(screen.getByTestId("matrix-filter-custom")).toHaveTextContent("Custom (0)");
    });

    it("resets targetLoaderVersion to latest when changing targetMc or targetLoader so old concrete build never leaks", async () => {
      const user = userEvent.setup();
      const previousPurpurRun: ServerUpgradeResponse = {
        ...UPGRADE_BASE,
        id: "upg-purpur-old",
        status: "planned",
        source_mc: "1.21.1",
        target_mc: "1.21.1",
        source_loader_id: "purpur",
        target_loader_id: "purpur",
        target_loader_version: "2329",
        matrix: {
          ...UPGRADE_BASE.matrix!,
          source_mc: "1.21.1",
          target_mc: "1.21.1",
          source_loader: { id: "purpur", version: "2329" },
          target_loader: { id: "purpur", version: "2329" },
          entries: [],
        },
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [previousPurpurRun],
        active_upgrade: previousPurpurRun,
        banner_active: false,
        reminder_72h_overdue: false,
      });
      mockApi.planServerUpgrade.mockResolvedValue({
        ...previousPurpurRun,
        id: "upg-purpur-new",
        target_mc: "1.21.11",
        target_loader_version: "2568",
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="simple"
          serverType="purpur"
          currentMc="1.21.1"
        />,
      );

      // Step 2 hydrated with old concrete build 2329 -> go back to Step 1
      await user.click(await screen.findByRole("button", { name: /^Back$/i }));

      const mcInput = await screen.findByLabelText("Target Minecraft");
      await user.clear(mcInput);
      await user.type(mcInput, "1.21.11");

      expect(
        screen.queryByRole("button", { name: /Run Compatibility Matrix/i }),
      ).not.toBeInTheDocument();
      await user.click(screen.getByRole("button", { name: /Check Compatibility/i }));

      await waitFor(() =>
        expect(mockApi.planServerUpgrade).toHaveBeenCalledWith(
          "srv-w5",
          expect.objectContaining({
            target_mc: "1.21.11",
            target_loader_id: "purpur",
            target_loader_version: "latest",
          }),
        ),
      );
    });

    it("shows opt-in --forceUpgrade checkbox only for forward Advanced Mode upgrades and passes force_upgrade_world when checked", async () => {
      const user = userEvent.setup();
      const forwardPlanned: ServerUpgradeResponse = {
        ...UPGRADE_BASE,
        id: "upg-fwd-1",
        mode: "advanced",
        status: "planned",
        source_mc: "1.20.4",
        target_mc: "1.21.4",
        source_loader_id: "paper",
        target_loader_id: "paper",
        targets_main: true,
        matrix: {
          ...UPGRADE_BASE.matrix!,
          source_mc: "1.20.4",
          target_mc: "1.21.4",
          has_blockers: false,
          blockers_count: 0,
        },
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [forwardPlanned],
        active_upgrade: forwardPlanned,
        banner_active: false,
        reminder_72h_overdue: false,
      });
      mockApi.prepareServerUpgradeTest.mockResolvedValue({
        upgrade: { ...forwardPlanned, status: "testing", upgrade_branch: "upgrade-1.21.4" },
        runtime: null,
        operation_id: null,
      });

      const fwdView = renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="advanced"
          serverType="paper"
          currentMc="1.20.4"
        />,
      );

      // Advance from Review (Step 2) to Apply / Test (Step 3)
      await user.click(await screen.findByRole("button", { name: "Review changes" }));

      // --forceUpgrade is hidden in default direct mode and revealed in sandbox mode
      expect(screen.queryByTestId("force-upgrade-world-toggle")).not.toBeInTheDocument();
      await user.click(await screen.findByTestId("apply-mode-sandbox"));

      const checkbox = (await screen.findByTestId(
        "force-upgrade-world-toggle",
      )) as HTMLInputElement;
      expect(checkbox).toBeInTheDocument();
      expect(checkbox.checked).toBe(false);
      expect(
        screen.getByText(/Verify all chunks upfront \(--forceUpgrade\)/i),
      ).toBeInTheDocument();

      await user.click(checkbox);
      expect(checkbox.checked).toBe(true);

      await user.click(screen.getByTestId("prepare-upgrade-test-btn"));
      await waitFor(() =>
        expect(mockApi.prepareServerUpgradeTest).toHaveBeenCalledWith(
          "srv-w5",
          "upg-fwd-1",
          expect.objectContaining({
            force_upgrade_world: true,
            start_test: true,
          }),
        ),
      );
      fwdView.unmount();

      // Downgrade (1.21.4 -> 1.20.4) hides the checkbox cleanly even in sandbox mode
      const downgradePlanned: ServerUpgradeResponse = {
        ...forwardPlanned,
        id: "upg-down-1",
        source_mc: "1.21.4",
        target_mc: "1.20.4",
        matrix: {
          ...forwardPlanned.matrix!,
          source_mc: "1.21.4",
          target_mc: "1.20.4",
        },
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [downgradePlanned],
        active_upgrade: downgradePlanned,
        banner_active: false,
        reminder_72h_overdue: false,
      });

      const downView = renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="advanced"
          serverType="paper"
          currentMc="1.21.4"
        />,
      );
      await user.click(await screen.findByRole("button", { name: "Review changes" }));
      await user.click(await screen.findByTestId("apply-mode-sandbox"));
      expect(await screen.findByTestId("prepare-upgrade-test-btn")).toBeInTheDocument();
      expect(
        screen.queryByTestId("force-upgrade-world-toggle"),
      ).not.toBeInTheDocument();
      downView.unmount();

      // Same MC version (1.21.4 -> 1.21.4) also hides the checkbox cleanly even in sandbox mode
      const samePlanned: ServerUpgradeResponse = {
        ...forwardPlanned,
        id: "upg-same-1",
        source_mc: "1.21.4",
        target_mc: "1.21.4",
        matrix: {
          ...forwardPlanned.matrix!,
          source_mc: "1.21.4",
          target_mc: "1.21.4",
        },
      };
      mockApi.listServerUpgrades.mockResolvedValue({
        server_id: "srv-w5",
        items: [samePlanned],
        active_upgrade: samePlanned,
        banner_active: false,
        reminder_72h_overdue: false,
      });

      renderWithProviders(
        <SafeUpgradeWizardModal
          serverId="srv-w5"
          isOpen
          onClose={vi.fn()}
          serverMode="advanced"
          serverType="paper"
          currentMc="1.21.4"
        />,
      );
      await user.click(await screen.findByRole("button", { name: "Review changes" }));
      await user.click(await screen.findByTestId("apply-mode-sandbox"));
      expect(await screen.findByTestId("prepare-upgrade-test-btn")).toBeInTheDocument();
      expect(
        screen.queryByTestId("force-upgrade-world-toggle"),
      ).not.toBeInTheDocument();
    });
  });

  describe("ManualBlockerUploadList (Wave 5)", () => {
    it("auto-matches multi-file drag-and-drop and updates state without stale closures", async () => {
      const blockers: ManualDownloadBlockerItem[] = [
        {
          path: "mods/alpha.jar",
          filename: "alpha.jar",
          project_id: 1,
          file_id: 101,
          webpage_url: "https://example.com/alpha",
          expected_size: 100,
          expected_sha1: "aaaa1111bbbb2222",
          expected_sha512: null,
          required: true,
          reason: "curseforge_distribution_disabled",
          blocker_type: "manual_download_required",
          resolved: false,
          resolved_sha256: null,
        },
        {
          path: "mods/beta.jar",
          filename: "beta.jar",
          project_id: 2,
          file_id: 202,
          webpage_url: "https://example.com/beta",
          expected_size: 200,
          expected_sha1: "cccc3333dddd4444",
          expected_sha512: null,
          required: true,
          reason: "curseforge_distribution_disabled",
          blocker_type: "manual_download_required",
          resolved: false,
          resolved_sha256: null,
        },
      ];

      function Harness() {
        const [items, setItems] = React.useState(blockers);
        return (
          <ManualBlockerUploadList
            blockers={items}
            onUploadFile={async (blocker) => {
              setItems((prev) =>
                prev.map((item) =>
                  item.path === blocker.path ? { ...item, resolved: true } : item,
                ),
              );
            }}
          />
        );
      }

      render(<Harness />);

      const list = screen.getByTestId("manual-blocker-upload-list");
      const fileA = new File(["a"], "alpha.jar", { type: "application/java-archive" });
      const fileB = new File(["b"], "beta.jar", { type: "application/java-archive" });

      fireEvent.drop(list, createFileDragEvent([fileA, fileB]));

      await waitFor(() => {
        expect(screen.getAllByText("Verified")).toHaveLength(2);
      });
      expect(screen.getByText("0 remaining")).toBeInTheDocument();
    });
  });
});
